// AES-256-GCM session vault: encrypted at rest under the owner-only profile
// root, with no OS data-protection API, no broker and no plaintext on disk,
// argv or logs.
import {
  createCipheriv,
  createDecipheriv,
  createHash,
  hkdfSync,
  randomBytes,
  randomUUID,
} from "node:crypto";
import { spawnSync } from "node:child_process";
import {
  lstatSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import {
  ManagedAuthError,
  MAX_SESSION_MS,
  sessionValues,
} from "./t-jira-auth-core.mjs";
import { helperEnv } from "./t-jira-auth-broker.mjs";
import { createLoginGuard } from "./t-jira-auth-otp.mjs";

const NAME = "session.aesgcm";
const LIMIT = 256 * 1024;
// Stored layout: magic (8) | nonce (12) | tag (16) | ciphertext. The magic is
// authenticated as additional data, so a legacy or foreign blob is refused
// instead of being interpreted.
const MAGIC = Buffer.from("TJAF2/1\n", "ascii");
const NONCE = 12;
const TAG = 16;
const LABEL = "t-jira-auth-file/2 aes-256-gcm";
const config = () =>
  new ManagedAuthError(
    "JIRA_AUTH_CONFIG",
    "Local Windows session vault is not configured"
  );
const unavailable = () =>
  new ManagedAuthError(
    "JIRA_AUTH_LOCAL_UNAVAILABLE",
    "Local Windows session vault unavailable"
  );
const required = () => new ManagedAuthError();
// Only the private-ACL assertion stays in PowerShell: Node cannot inspect a
// Windows owner-only ACL directly. Encryption happens in this process.
const NATIVE = String.raw`
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$x = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd())) | ConvertFrom-Json
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Assert-Private([string]$path) {
  $d = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($path))
  if ($d.DriveType -ne [IO.DriveType]::Fixed) { exit 2 }
  $acl = Get-Acl -LiteralPath $path
  if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid) { exit 2 }
  $descriptor = [Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
  if ($null -eq $descriptor.DiscretionaryAcl -or
      -not ($descriptor.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclPresent)) { exit 2 }
  foreach ($rule in $acl.Access) {
    if ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Allow) {
      $allowed = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
      if ($allowed -notin @($sid,'S-1-5-18','S-1-5-32-544')) { exit 2 }
    }
  }
}
if ($x.action -eq 'private') {
  Assert-Private ([string]$x.root)
  Assert-Private ([string]$x.path)
  [Console]::Out.Write('private')
} else { exit 2 }
`;
function native(input) {
  const exe = join(
    process.env.SystemRoot ?? "C:\\Windows",
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe"
  );
  const result = spawnSync(
    exe,
    [
      "-NoProfile",
      "-NonInteractive",
      "-EncodedCommand",
      Buffer.from(NATIVE, "utf16le").toString("base64"),
    ],
    {
      input: Buffer.from(JSON.stringify(input), "utf8").toString("base64"),
      encoding: "utf8",
      timeout: 15000,
      maxBuffer: 4 * 1024 * 1024,
      windowsHide: true,
      env: helperEnv(),
    }
  );
  if (result.error || result.status !== 0) {
    if (result.status === 2) throw config();
    throw unavailable();
  }
  return result.stdout.trim();
}
function assertPrivate(root, path) {
  if (native({ action: "private", root, path }) !== "private") throw config();
}
function privateRoot(value) {
  if (
    process.platform !== "win32" ||
    typeof value !== "string" ||
    !/^[A-Za-z]:[\\/]/.test(value)
  )
    throw config();
  try {
    const real = realpathSync(value);
    if (!/^[A-Za-z]:[\\/]/.test(real) || !statSync(real).isDirectory())
      throw config();
    return real;
  } catch {
    throw config();
  }
}
// Domain-separated HKDF-SHA256: the owner-only profile key is the input keying
// material, the profile binding is the salt and a fixed label is the info. A
// wrong key or a foreign binding derives a different AES key, so the GCM tag
// never verifies and the record is refused without a fallback.
function vaultKey(profile, binding) {
  const key = profile?.key;
  if (!Buffer.isBuffer(key) || key.length !== 32) throw config();
  return Buffer.from(
    hkdfSync(
      "sha256",
      key,
      Buffer.from(binding, "utf8"),
      Buffer.from(`${LABEL}/record`, "utf8"),
      32
    )
  );
}
function seal(key, text) {
  const nonce = randomBytes(NONCE);
  const cipher = createCipheriv("aes-256-gcm", key, nonce);
  cipher.setAAD(MAGIC);
  const body = Buffer.concat([cipher.update(text, "utf8"), cipher.final()]);
  return Buffer.concat([MAGIC, nonce, cipher.getAuthTag(), body]);
}
function open(key, raw) {
  if (
    raw.length < MAGIC.length + NONCE + TAG ||
    raw.length > LIMIT ||
    !raw.subarray(0, MAGIC.length).equals(MAGIC)
  )
    throw required();
  try {
    const decipher = createDecipheriv(
      "aes-256-gcm",
      key,
      raw.subarray(MAGIC.length, MAGIC.length + NONCE)
    );
    decipher.setAAD(MAGIC);
    decipher.setAuthTag(
      raw.subarray(MAGIC.length + NONCE, MAGIC.length + NONCE + TAG)
    );
    return Buffer.concat([
      decipher.update(raw.subarray(MAGIC.length + NONCE + TAG)),
      decipher.final(),
    ]).toString("utf8");
  } catch {
    throw required();
  }
}
// The stored object is kept unchanged, including epoch: the caller decides
// whether the durable session still belongs to the current worker.
function recordValue(value, binding, now) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const keys = Object.keys(value).sort().join();
  if (
    keys !== "binding,cookie,epoch,expiresAt,id" &&
    keys !== "atlToken,binding,cookie,epoch,expiresAt,id"
  )
    return false;
  if (typeof value.id !== "string" || !value.id || value.id.length > 64)
    return false;
  if (
    value.binding !== binding ||
    typeof value.epoch !== "string" ||
    !value.epoch ||
    value.epoch.length > 128
  )
    return false;
  if (
    !Number.isSafeInteger(value.expiresAt) ||
    value.expiresAt <= now ||
    value.expiresAt > now + MAX_SESSION_MS
  )
    return false;
  try {
    sessionValues(value);
    return true;
  } catch {
    return false;
  }
}
export function fileVault(profile, state, now = Date.now) {
  const root = privateRoot(profile?.root);
  const binding = profile?.binding;
  if (typeof binding !== "string" || !binding || binding.length > 128)
    throw config();
  const key = vaultKey(profile, binding);
  const path = join(root, NAME);
  const lock = join(root, "login.lock");
  const guard = createLoginGuard(lock, state);
  // A concurrent login may only reuse the rejected record. Mark that ID
  // without touching a replacement or taking over the other process's lock.
  const rejection = (id) =>
    join(root, "rejected-" + createHash("sha256").update(id).digest("hex"));
  function pruneRejections(currentId) {
    // Login and close hold the writer lock. Never prune the current ID,
    // even if a concurrent response rejected it just after the rename.
    const keep = currentId && rejection(currentId);
    try {
      for (const name of readdirSync(root)) {
        if (!/^rejected-[a-f0-9]{64}$/.test(name)) continue;
        const marker = join(root, name);
        if (marker !== keep) unlinkSync(marker);
      }
    } catch {
      // Stale markers cannot match a new UUID. Retry on the next save.
    }
  }
  function remove() {
    try {
      unlinkSync(path);
    } catch (error) {
      if (error.code !== "ENOENT") throw unavailable();
    }
  }
  function read() {
    let stat;
    try {
      stat = lstatSync(path);
    } catch (error) {
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > LIMIT)
      throw required();
    assertPrivate(root, path);
    let raw;
    try {
      raw = readFileSync(path);
    } catch (error) {
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    let value;
    try {
      value = JSON.parse(open(key, raw));
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      throw required();
    }
    if (!recordValue(value, binding, now())) throw required();
    try {
      lstatSync(rejection(value.id));
      throw required();
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      if (error.code !== "ENOENT") throw unavailable();
    }
    // A concurrent save replaces this file and prunes older rejection
    // markers. If that happened after the marker check above, the ciphertext
    // opened earlier is stale: returning it would revive a session whose
    // replacement already pruned it. Re-read and require the exact bytes.
    try {
      stat = lstatSync(path);
      if (
        !stat.isFile() ||
        stat.isSymbolicLink() ||
        stat.size > LIMIT ||
        !readFileSync(path).equals(raw)
      )
        throw required();
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    return value;
  }
  return {
    load() {
      return read();
    },
    save(value) {
      if (!recordValue(value, binding, now()))
        throw new ManagedAuthError(
          "JIRA_AUTH_PROVIDER_RESULT",
          "Login provider returned an invalid session"
        );
      const sealed = seal(key, JSON.stringify(value));
      const tmp = `${path}.${randomUUID()}.tmp`;
      try {
        writeFileSync(tmp, sealed, { flag: "wx", mode: 0o600, flush: true });
        assertPrivate(root, tmp);
        renameSync(tmp, path);
        pruneRejections(value.id);
      } catch (error) {
        if (error instanceof ManagedAuthError) throw error;
        throw unavailable();
      } finally {
        try {
          unlinkSync(tmp);
        } catch {}
      }
    },
    clear() {
      return guard.clear(() => {
        remove();
        pruneRejections();
      });
    },
    invalidate(id) {
      if (typeof id !== "string" || !id) return;
      // Never re-read or delete a possibly newer session on a denial.
      // A fresh login always generates a new UUID and prunes old markers.
      try {
        writeFileSync(rejection(id), "", { flag: "wx", mode: 0o600 });
        return;
      } catch (error) {
        if (error.code === "EEXIST") return;
      }
      // The durable rejection cannot be recorded. Fail closed: take the
      // writer lock so a replacement login cannot interleave, then delete the
      // stored record only when it is still the rejected session. A newer
      // session is preserved, and its own login pruned the old marker.
      let owned = false;
      try {
        writeFileSync(lock, "locked\n", { flag: "wx", mode: 0o600 });
        owned = true;
      } catch {}
      if (owned) {
        try {
          let current;
          try {
            current = read();
          } catch (error) {
            if (
              !(
                error instanceof ManagedAuthError &&
                error.code === "JIRA_AUTH_REQUIRED"
              )
            )
              throw error;
          }
          if (current?.id === id) remove();
        } finally {
          try {
            unlinkSync(lock);
          } catch {}
        }
      }
      throw unavailable();
    },
    exclusive: guard.exclusive,
  };
}
