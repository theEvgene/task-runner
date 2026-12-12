// DPAPI CurrentUser session vault: encrypted at rest, no broker and no
// plaintext on disk, argv or logs.
import { randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";
import {
  lstatSync,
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

const NAME = "session.dpapi";
const LIMIT = 256 * 1024;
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
// All request data travels on stdin; the script is fixed, never interpolated.
// Decrypted plaintext leaves this helper only on a pipe, never in argv.
const NATIVE = String.raw`
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Security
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
} elseif ($x.action -eq 'protect') {
  Assert-Private ([string]$x.root)
  try {
    $b = [Text.Encoding]::UTF8.GetBytes([string]$x.text)
    $p = [Security.Cryptography.ProtectedData]::Protect($b, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
  } catch { exit 1 }
  [Console]::Out.Write([Convert]::ToBase64String($p))
} elseif ($x.action -eq 'load') {
  Assert-Private ([string]$x.root)
  Assert-Private ([string]$x.path)
  try {
    $b = [IO.File]::ReadAllBytes([string]$x.path)
    if ($b.Length -gt 262144) { exit 2 }
    $u = [Security.Cryptography.ProtectedData]::Unprotect($b, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
  } catch { exit 3 }
  [Console]::Out.Write([Convert]::ToBase64String($u))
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
    if (result.status === 3) throw required();
    throw unavailable();
  }
  return result.stdout.trim();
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
  const path = join(root, NAME);
  const lock = join(root, "login.lock");
  const guard = createLoginGuard(lock, state);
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
    let value;
    try {
      value = JSON.parse(
        Buffer.from(native({ action: "load", root, path }), "base64").toString(
          "utf8"
        )
      );
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      throw required();
    }
    if (!recordValue(value, binding, now())) throw required();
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
      const sealed = Buffer.from(
        native({ action: "protect", root, text: JSON.stringify(value) }),
        "base64"
      );
      const tmp = `${path}.${randomUUID()}.tmp`;
      try {
        writeFileSync(tmp, sealed, { flag: "wx", mode: 0o600, flush: true });
        if (native({ action: "private", root, path: tmp }) !== "private")
          throw unavailable();
        renameSync(tmp, path);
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
      return guard.clear(remove);
    },
    invalidate(id) {
      if (typeof id !== "string" || !id) return;
      // The response hook is synchronous. Serialize compare-and-delete with
      // login and close, leaving any existing lock to its owner.
      try {
        writeFileSync(lock, "locked\n", { flag: "wx", mode: 0o600 });
      } catch {
        return;
      }
      try {
        if (read().id === id) remove();
      } finally {
        unlinkSync(lock);
      }
    },
    exclusive: guard.exclusive,
  };
}
