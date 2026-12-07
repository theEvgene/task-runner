import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import { isAbsolute, resolve, win32 } from "node:path";

const MAX_COOKIE_BYTES = 64 * 1024;
const OWNER_HINT =
  "On Lenovo, restore the owner-provided jira-cookie.txt and its verified jira-cookie*.lnk; never paste credentials into commands or logs. For an existing write, inspect status/resume with its original --op-id.";

export class JiraSessionError extends Error {
  constructor(code, message, hint = OWNER_HINT) {
    super(message);
    this.name = "JiraSessionError";
    this.code = code;
    this.hint = hint;
  }
}

const unverified = () =>
  new JiraSessionError("JIRA_SESSION_UNVERIFIED", "Lenovo Jira cookie discovery is unverified");
const missing = () =>
  new JiraSessionError("JIRA_SESSION_MISSING", "The verified Lenovo Jira cookie file is missing");
const unreadable = () =>
  new JiraSessionError("JIRA_SESSION_UNREADABLE", "The verified Lenovo Jira cookie file cannot be read");
const invalid = () =>
  new JiraSessionError("JIRA_SESSION_INVALID", "The Lenovo Jira cookie file must contain one bounded Cookie header value");

// Only shortcut metadata leaves this child process; it never opens the target.
// This fixed program is not assembled from CLI arguments or user data.
const DISCOVERY = String.raw`
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$profilePath = [Environment]::GetFolderPath('UserProfile')
$localData = [Environment]::GetFolderPath('LocalApplicationData')
if (-not $profilePath -or -not $localData) { throw 'Profile folders unavailable' }
$linkDir = Join-Path $profilePath 'Documents\performance\task-runner'
$expected = Join-Path $localData 'LanTaskRunnerData\private\jira-cookie.txt'
$shell = New-Object -ComObject WScript.Shell
$targets = @(Get-ChildItem -LiteralPath $linkDir -Filter 'jira-cookie*.lnk' -File -Force | ForEach-Object {
    try { $shell.CreateShortcut($_.FullName).TargetPath } catch { }
})
@{ expected = $expected; targets = $targets } | ConvertTo-Json -Compress
`;

export function discoverWindowsCookie({
  platform = process.platform,
  env = process.env,
  run = execFileSync,
} = {}) {
  if (platform !== "win32") throw unverified();
  const systemRoot = env.SystemRoot ?? env.WINDIR ?? "";
  if (!/^[A-Za-z]:[\\/]/.test(systemRoot)) throw unverified();
  const childEnv = Object.fromEntries(
    Object.entries(env).filter(([key]) =>
      !["JIRA_SESSION_COOKIE", "JIRA_ATL_TOKEN"].includes(key.toUpperCase())
    )
  );
  try {
    const executable = win32.join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
    const stdout = run(executable, ["-NoProfile", "-NonInteractive", "-Command", DISCOVERY], {
      env: childEnv,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      timeout: 10_000,
      maxBuffer: 128 * 1024,
    });
    return JSON.parse(stdout.replace(/^\uFEFF/, ""));
  } catch {
    // Never serialize child stdout/stderr, paths or exceptions.
    throw unverified();
  }
}

function localAbsolute(path) {
  return typeof path === "string" && isAbsolute(path) &&
    (process.platform !== "win32" || /^[A-Za-z]:[\\/]/.test(path));
}

function samePath(a, b) {
  if (!localAbsolute(a) || !localAbsolute(b)) return false;
  const canonical = (value) => process.platform === "win32"
    ? resolve(value).toLowerCase()
    : resolve(value);
  return canonical(a) === canonical(b);
}

export function loadOwnerCookie({ discover = discoverWindowsCookie, io = fs } = {}) {
  let metadata;
  try {
    metadata = discover();
  } catch {
    throw unverified();
  }
  const { expected, targets } = metadata ?? {};
  if (!localAbsolute(expected) || !Array.isArray(targets) ||
      !targets.some((target) => samePath(target, expected))) throw unverified();

  // Never open a shortcut target other than the verified private file.
  // Refuse redirects, directories and mismatched path/file identities.
  let fd;
  let bytes;
  try {
    const before = io.lstatSync(expected);
    if (!before.isFile() || !samePath(io.realpathSync(expected), expected)) throw unverified();
    fd = io.openSync(expected, "r");
    const opened = io.fstatSync(fd);
    if (!opened.isFile() || opened.dev !== before.dev || opened.ino !== before.ino ||
        !samePath(io.realpathSync(expected), expected)) throw unverified();
    if (opened.size > MAX_COOKIE_BYTES) throw invalid();
    bytes = Buffer.alloc(MAX_COOKIE_BYTES + 1);
    let used = 0;
    while (used < bytes.length) {
      const count = io.readSync(fd, bytes, used, bytes.length - used, null);
      if (count === 0) break;
      used += count;
    }
    if (used > MAX_COOKIE_BYTES) throw invalid();
    const cookie = bytes.subarray(0, used).toString("utf8").trim();
    if (!cookie) throw new JiraSessionError("JIRA_SESSION_EMPTY", "The Lenovo Jira cookie file is empty");
    // Cookie header only: no embedded newline, control character or invalid UTF-8.
    if (!/^[\x20-\x7e]+$/.test(cookie) || !/^[^=;\s]+\s*=/.test(cookie)) throw invalid();
    return cookie;
  } catch (error) {
    if (error instanceof JiraSessionError) throw error;
    if (error?.code === "ENOENT") throw missing();
    throw unreadable();
  } finally {
    bytes?.fill(0);
    if (fd !== undefined) {
      try { io.closeSync(fd); } catch { throw unreadable(); }
    }
  }
}

function isLoopbackOrigin(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  } catch {
    return false;
  }
}

// Called only by the local CLI's existing transport factory; no cache or env mutation.
// Test mode has its own loopback-only trust boundary, never the production host.
export function jiraSessionOptions({ env = process.env, loadCookie = loadOwnerCookie } = {}) {
  const test = env.JIRA_PROTOCOL_TEST_MODE === "1";
  if (test && !isLoopbackOrigin(env.JIRA_BASE_URL)) {
    throw new JiraSessionError("JIRA_SESSION_TEST_ORIGIN", "Jira fixture mode requires an explicit HTTP(S) loopback origin", "Use synthetic fixture credentials with a loopback JIRA_BASE_URL.");
  }
  return {
    origin: env.JIRA_BASE_URL,
    cookie: test ? env.JIRA_SESSION_COOKIE : loadCookie(),
    atlToken: env.JIRA_ATL_TOKEN,
    allowTestOrigin: test,
  };
}
