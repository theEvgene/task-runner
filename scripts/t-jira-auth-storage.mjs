// Plain-text managed session under the current user's Documents tree. The
// session is readable JSON by explicit user decision; a profile-key HMAC keeps
// authenticity and a strict current-user-only ACL guards the plaintext.
import { createHmac, timingSafeEqual } from "node:crypto";
import { scopedCheck } from "./t-jira-auth-pipe.mjs";
export { withNativeChecks } from "./t-jira-auth-pipe.mjs";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  lstatSync,
  mkdirSync,
  realpathSync,
  statSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { ManagedAuthError } from "./t-jira-auth-core.mjs";
import { helperEnv } from "./t-jira-auth-broker.mjs";

export const SESSION_FILE = "session.txt";
export const SESSION_SCHEMA = "t-jira-session-file/1";
export const MAX_STORE_BYTES = 256 * 1024;
const MAC_LABEL = "t-jira-session-file/1";
const config = () =>
  new ManagedAuthError(
    "JIRA_AUTH_CONFIG",
    "Local Windows session storage is not configured"
  );
const unavailable = () =>
  new ManagedAuthError(
    "JIRA_AUTH_LOCAL_UNAVAILABLE",
    "Local Windows session storage unavailable"
  );
const required = () => new ManagedAuthError();
// Only the ACL assertions and the owner-only reset live in PowerShell: Node
// cannot inspect or rewrite a Windows DACL. No plaintext is written before the
// directory and the temporary file pass Assert-OwnerOnly.
export const privateAclScript = String.raw`
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Import-Module -Name ([IO.Path]::Combine($PSHOME, 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1'))
Import-Module -Name ([IO.Path]::Combine($PSHOME, 'Modules/Microsoft.PowerShell.Utility/Microsoft.PowerShell.Utility.psd1'))
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Assert-Fixed([string]$path) {
  $d = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($path))
  if ($d.DriveType -ne [IO.DriveType]::Fixed) { exit 2 }
}
function Get-AllowSids([string]$path, [bool]$protected = $false) {
  $acl = Microsoft.PowerShell.Security\Get-Acl -LiteralPath $path
  if ($protected -and -not $acl.AreAccessRulesProtected) { exit 2 }
  if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid) { return $null }
  $descriptor = [Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
  if ($null -eq $descriptor.DiscretionaryAcl -or
      -not ($descriptor.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclPresent)) { return $null }
  $sids = @()
  foreach ($ace in $descriptor.DiscretionaryAcl) {
    if ($ace.AceType -notin @([Security.AccessControl.AceType]::AccessAllowed,[Security.AccessControl.AceType]::AccessDenied)) { exit 2 }
    if ($protected -and ($ace.IsInherited -or $ace.SecurityIdentifier.Value -ne $sid)) { exit 2 }
  }
  foreach ($rule in $acl.Access) {
    if ($protected -and $rule.IsInherited) { exit 2 }
    if ($rule.AccessControlType -eq [Security.AccessControl.AccessControlType]::Allow) {
      $sids += $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
    }
  }
  return $sids
}
function Assert-Private([string]$path) {
  Assert-Fixed $path
  $sids = Get-AllowSids $path
  if ($null -eq $sids) { exit 2 }
  foreach ($allowed in $sids) {
    if ($allowed -notin @($sid,'S-1-5-18','S-1-5-32-544')) { exit 2 }
  }
}
function Assert-OwnerOnly([string]$path) {
  Assert-Fixed $path
  $sids = Get-AllowSids $path $true
  if ($null -eq $sids -or $sids.Count -eq 0) { exit 2 }
  foreach ($allowed in $sids) {
    if ($allowed -ne $sid) { exit 2 }
  }
}
function Set-OwnerOnly([string]$path) {
  Assert-Fixed $path
  $previous = Microsoft.PowerShell.Security\Get-Acl -LiteralPath $path
  if ($previous.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid) { exit 2 }
  $sidObject = [Security.Principal.WindowsIdentity]::GetCurrent().User
  if ([IO.Directory]::Exists($path)) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
      $sidObject,
      [Security.AccessControl.FileSystemRights]::FullControl,
      [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',
      [Security.AccessControl.PropagationFlags]::None,
      [Security.AccessControl.AccessControlType]::Allow))
    [IO.Directory]::SetAccessControl($path, $acl)
  } elseif ([IO.File]::Exists($path)) {
    $acl = [Security.AccessControl.FileSecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
      $sidObject,
      [Security.AccessControl.FileSystemRights]::FullControl,
      [Security.AccessControl.InheritanceFlags]::None,
      [Security.AccessControl.PropagationFlags]::None,
      [Security.AccessControl.AccessControlType]::Allow))
    [IO.File]::SetAccessControl($path, $acl)
  } else { exit 2 }
  Assert-OwnerOnly $path
}
`;
const NATIVE = String.raw`${privateAclScript}while ($null -ne ($line = [Console]::In.ReadLine())) {
$x = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)) | ConvertFrom-Json
if ($x.action -eq 'private') {
  Assert-Private ([string]$x.path)
  [Console]::Out.Write('private')
} elseif ($x.action -eq 'worker') {
  Import-Module -Name (Join-Path $PSHOME 'Modules/CimCmdlets/CimCmdlets.psd1')
  foreach ($path in $x.privatePaths) { Assert-Private ([string]$path) }
  $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + [int]$x.pid)
  if (!$p -or !$p.CommandLine -or !$p.CreationDate) { exit 2 }
  $owner = Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid
  if ($owner.ReturnValue -ne 0 -or $owner.Sid -ne $sid) { exit 2 }
  $marker = [regex]::Escape([string]$x.worker)
  if ($p.CommandLine -notmatch ('(?i)(?:^|\s)(?:"' + $marker + '"|' + $marker + ')(?=\s|$)')) { exit 2 }
  [Console]::Out.Write($p.CreationDate.ToUniversalTime().Ticks.ToString())
} elseif ($x.action -eq 'owner') {
  foreach ($path in $x.paths) { Assert-OwnerOnly ([string]$path) }
  [Console]::Out.Write('private')
} elseif ($x.action -eq 'temporary') {
  Assert-OwnerOnly ([string]$x.root)
  $p = [string]$x.path
  if (-not [IO.File]::Exists($p) -or ([IO.FileInfo]::new($p)).Length -ne 0) { exit 2 }
  Set-OwnerOnly $p
  [Console]::Out.Write('private')
} elseif ($x.action -eq 'fixed') {
  Assert-Fixed ([string]$x.path)
  [Console]::Out.Write('fixed')
} elseif ($x.action -eq 'store') {
  $p = [string]$x.path
  Set-OwnerOnly $p
  [Console]::Out.Write('private')
} elseif ($x.action -eq 'documents') {
  $p = [Environment]::GetFolderPath([Environment+SpecialFolder]::MyDocuments)
  if ([string]::IsNullOrWhiteSpace($p)) { exit 2 }
  [Console]::Out.Write($p)
} else { exit 2 }
[Console]::Out.WriteLine('|ok')
}
`;
export function nativeCheck(input, local = false) {
  const exe = join(
    process.env.SystemRoot ?? "C:\\Windows",
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe"
  );
  const args = [
    "-NoProfile",
    "-NonInteractive",
    "-EncodedCommand",
    Buffer.from(NATIVE, "utf16le").toString("base64"),
  ];
  const data = Buffer.from(JSON.stringify(input), "utf8").toString("base64");
  const env = helperEnv();
  const scoped = scopedCheck(exe, args, data, env);
  const result =
    scoped ??
    spawnSync(exe, args, {
      input: data,
      encoding: "utf8",
      timeout: 15000,
      maxBuffer: 4 * 1024 * 1024,
      windowsHide: true,
      env,
    });
  if (result.error || result.status !== 0) {
    if (local)
      throw new ManagedAuthError(
        "JIRA_AUTH_LOCAL_UNAVAILABLE",
        "Local Windows session or worker proof unavailable"
      );
    if (result.status === 2) throw config();
    throw unavailable();
  }
  const output = result.stdout.trim();
  if (scoped) return output;
  if (!output.endsWith("|ok")) throw unavailable();
  return output.slice(0, -3).trim();
}
const fixed = (value) =>
  typeof value === "string" && /^[A-Za-z]:[\\/]/.test(value);
function assertNoLinks(path) {
  let current = path;
  for (;;) {
    if (lstatSync(current).isSymbolicLink()) throw config();
    const parent = dirname(current);
    if (parent === current) return;
    current = parent;
  }
}
// A session must never land in a checkout or below .git, even when the user
// redirects Documents. The walk covers an existing worktree root.
function assertNoGit(path) {
  if (path.split(/[\\/]/).some((part) => /^\.git$/i.test(part))) throw config();
  let current = path;
  for (;;) {
    if (existsSync(join(current, ".git"))) throw config();
    const parent = dirname(current);
    if (parent === current) return;
    current = parent;
  }
}
export function checkStorePath(path) {
  assertNoLinks(path);
  assertNoGit(path);
}
function nearestExisting(path) {
  let current = path;
  for (;;) {
    try {
      lstatSync(current);
      return current;
    } catch (error) {
      if (error.code !== "ENOENT") throw config();
      const parent = dirname(current);
      if (parent === current) throw config();
      current = parent;
    }
  }
}
export function hasSessionDirectory(path) {
  const existing = nearestExisting(path);
  checkStorePath(existing);
  return existing === path;
}
// The profile root keeps its existing private-DACL contract and holds only the
// lock, permits and configuration. The session root is stricter.
export function resolvePrivateDirectory(value) {
  if (process.platform !== "win32" || !fixed(value)) throw config();
  try {
    const target = resolve(value);
    assertNoLinks(nearestExisting(target));
    assertNoGit(nearestExisting(target));
    const real = realpathSync(target);
    if (!fixed(real) || !statSync(real).isDirectory()) throw config();
    if (nativeCheck({ action: "private", path: real }) !== "private")
      throw config();
    return real;
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    throw config();
  }
}
// The owner-only directory is created (or tightened) before the caller writes
// any plaintext. A linked or Git-backed path refuses without creating a file.
export function resolveSessionStore(value) {
  if (process.platform !== "win32" || !fixed(value)) throw config();
  try {
    const target = resolve(value);
    const existing = nearestExisting(target);
    assertNoLinks(existing);
    assertNoGit(existing);
    if (nativeCheck({ action: "fixed", path: existing }) !== "fixed")
      throw config();
    mkdirSync(target, { recursive: true });
    assertNoLinks(target);
    assertNoGit(target);
    const real = realpathSync(target);
    if (!fixed(real) || !statSync(real).isDirectory()) throw config();
    if (nativeCheck({ action: "store", path: real }) !== "private")
      throw config();
    return real;
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    throw config();
  }
}
export function documentsDirectory() {
  if (process.platform !== "win32") throw config();
  try {
    const value = nativeCheck({ action: "documents" });
    if (!fixed(value)) throw config();
    const target = resolve(value);
    assertNoLinks(target);
    const real = realpathSync(target);
    if (
      !fixed(real) ||
      !statSync(real).isDirectory() ||
      lstatSync(real).isSymbolicLink()
    )
      throw config();
    return real;
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    throw config();
  }
}
export function sessionRootFrom(documents) {
  if (!fixed(documents)) throw config();
  return join(documents, "performance", "task-runner", "jira-auth");
}
export function assertOwnerOnly(...paths) {
  if (nativeCheck({ action: "owner", paths }) !== "private") throw config();
}
export function protectTemporary(root, path) {
  if (nativeCheck({ action: "temporary", root, path }) !== "private")
    throw config();
}
// Explicit field order makes the MAC independent of stored key order and
// immune to prototype-key tricks in a parsed object.
function canonical(record) {
  return JSON.stringify([
    record.id,
    record.binding,
    record.epoch,
    record.expiresAt,
    record.cookie,
    record.atlToken === undefined ? null : record.atlToken,
  ]);
}
export function sessionMac(key, record) {
  if (!Buffer.isBuffer(key) || key.length !== 32) throw config();
  return createHmac("sha256", key)
    .update(MAC_LABEL, "utf8")
    .update("\0", "utf8")
    .update(canonical(record), "utf8")
    .digest("hex");
}
export function encodeSession(record, key) {
  const bytes = Buffer.from(
    JSON.stringify(
      {
        schema: SESSION_SCHEMA,
        mac: sessionMac(key, record),
        record,
      },
      null,
      2
    ) + "\n",
    "utf8"
  );
  if (bytes.length > MAX_STORE_BYTES) throw unavailable();
  return bytes;
}
export function decodeSession(raw, key) {
  if (raw.length > MAX_STORE_BYTES) throw required();
  let envelope;
  try {
    envelope = JSON.parse(
      new TextDecoder("utf-8", { fatal: true }).decode(raw)
    );
  } catch {
    throw required();
  }
  if (!envelope || typeof envelope !== "object" || Array.isArray(envelope))
    throw required();
  if (Object.keys(envelope).sort().join() !== "mac,record,schema")
    throw required();
  if (
    envelope.schema !== SESSION_SCHEMA ||
    typeof envelope.mac !== "string" ||
    !/^[0-9a-f]{64}$/.test(envelope.mac)
  )
    throw required();
  if (
    !envelope.record ||
    typeof envelope.record !== "object" ||
    Array.isArray(envelope.record)
  )
    throw required();
  const expected = Buffer.from(sessionMac(key, envelope.record), "hex");
  const actual = Buffer.from(envelope.mac, "hex");
  if (expected.length !== actual.length || !timingSafeEqual(expected, actual))
    throw required();
  return envelope.record;
}
