import { execFile } from "node:child_process";
import { realpathSync, statSync } from "node:fs";
import { basename, delimiter, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JiraSessionError } from "../t-jira-auth-core.mjs";

// DevPlatform access token source. The Spirit CLI only prints the token; every
// Jira HTTP request is made by this client with an explicit Bearer header.
const CWD = fileURLToPath(new URL("../", import.meta.url));
const HINT =
  "Authenticate the Spirit profile of the Lenovo worker account (dp auth login), then retry the read. A write with an unknown outcome is recovered by its original operation ID, never repeated. No token or raw command output is ever printed.";
const MAX_TOKEN = 65_536;
const TOKEN = /^[A-Za-z0-9._~+/-]+=*$/;
const fail = (code, message, status) =>
  new JiraSessionError(code, message, HINT, status);

function isWindowsAbsolute(value) {
  return /^[A-Za-z]:[\\/]/.test(value);
}

export function resolveDp(env = process.env) {
  const path = Object.entries(env).find(([key]) => key.toUpperCase() === "PATH")?.[1] ?? "";
  const candidates = env.T_JIRA_DP_EXE
    ? [env.T_JIRA_DP_EXE]
    : path
        .split(delimiter)
        .filter((dir) => isAbsolute(dir))
        .map((dir) => join(dir, "dp.exe"));
  for (const candidate of candidates) {
    if (
      !isAbsolute(candidate) ||
      (process.platform === "win32" && !isWindowsAbsolute(candidate)) ||
      /^\\\\/.test(candidate) ||
      basename(candidate).toLowerCase() !== "dp.exe"
    )
      continue;
    try {
      const resolved = realpathSync(candidate);
      if (!/^\\\\/.test(resolved) && statSync(resolved).isFile()) return resolved;
    } catch {
      /* Continue only through the configured installation search. */
    }
  }
  throw fail(
    "JIRA_TOKEN_DP_MISSING",
    "Trusted Spirit dp.exe installation was not found"
  );
}

// The child gets the profile environment but never an inherited Jira credential.
export function dpEnvironment(env) {
  const excluded = new Set([
    "JIRA_TOKEN",
    "JIRA_TEST_TOKEN",
    "JIRA_SESSION_COOKIE",
    "JIRA_ATL_TOKEN",
    "T_JIRA_LEGACY_SESSION_COOKIE",
    "T_JIRA_LEGACY_ATL_TOKEN",
    "DP_NO_WARNINGS",
  ]);
  return {
    ...Object.fromEntries(
      Object.entries(env).filter(([name]) => !excluded.has(name.toUpperCase()))
    ),
    DP_NO_WARNINGS: "true",
  };
}

export function runBounded(
  exe,
  argv,
  { env, cwd = CWD, timeout = 20_000, maxBuffer = 1 * 1024 * 1024 } = {}
) {
  return new Promise((resolve, reject) => {
    try {
      const child = execFile(
        exe,
        argv,
        {
          env,
          cwd,
          shell: false,
          windowsHide: true,
          timeout,
          maxBuffer,
          encoding: "buffer",
        },
        (err, stdout) => {
          if (!err) return resolve(stdout);
          if (err.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")
            return reject(
              fail("JIRA_TOKEN_OUTPUT_LIMIT", "Spirit token output exceeded the configured limit")
            );
          if (err.killed || err.signal)
            return reject(fail("JIRA_TOKEN_TIMEOUT", "Spirit token command did not complete"));
          if (typeof err.code !== "number")
            return reject(fail("JIRA_TOKEN_SPAWN", "Could not start Spirit"));
          // Inspect only to classify; never relay child output.
          reject(fail("JIRA_TOKEN_FAILED", "Spirit token command failed"));
        }
      );
      child.stdin?.end();
      child.stdin?.on("error", () => {});
    } catch {
      reject(fail("JIRA_TOKEN_SPAWN", "Could not start Spirit"));
    }
  });
}

export function createTokenProvider({
  env = process.env,
  resolveExecutable = resolveDp,
  run = runBounded,
} = {}) {
  const executable = resolveExecutable(env);
  const childEnv = dpEnvironment(env);
  let cached;
  return async function token() {
    if (cached) return cached;
    const output = await run(executable, ["auth", "print-token"], {
      env: childEnv,
    });
    const value = output.toString("utf8").trim();
    if (!value || value.length > MAX_TOKEN || !TOKEN.test(value))
      throw fail("JIRA_TOKEN_INVALID", "Spirit returned no valid access token");
    cached = value;
    return cached;
  };
}
