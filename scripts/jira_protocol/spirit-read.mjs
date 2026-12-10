import { execFile } from "node:child_process";
import { realpathSync, statSync } from "node:fs";
import { basename, delimiter, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JiraSessionError } from "../t-jira-session.mjs";
import { ManagedAuthError } from "../t-jira-auth-core.mjs";

const ORIGIN = "https://jira3.tcsbank.ru";
const CWD = fileURLToPath(new URL("../", import.meta.url));
const HINT = "Restore the Spirit Jira session on Lenovo under the signed worker account; then retry the read. No alternate authentication is attempted.";
const fail = (code, message, status) => new JiraSessionError(code, message, HINT, status);
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);

export function resolveSpirit(env = process.env) {
  const path = Object.entries(env).find(([key]) => key.toUpperCase() === "PATH")?.[1] ?? "";
  const candidates = env.T_JIRA_DP_EXE
    ? [env.T_JIRA_DP_EXE]
    : path.split(delimiter).filter(dir => isAbsolute(dir)).map(dir => join(dir, "dp.exe"));
  for (const candidate of candidates) {
    if (!isAbsolute(candidate) || (process.platform === "win32" && !/^[A-Za-z]:[\\/]/.test(candidate)) || /^\\\\/.test(candidate) || basename(candidate).toLowerCase() !== "dp.exe") continue;
    try {
      const resolved = realpathSync(candidate);
      if (!/^\\\\/.test(resolved) && statSync(resolved).isFile()) return resolved;
    } catch { /* Continue only through the configured installation search. */ }
  }
  throw fail("JIRA_SPIRIT_MISSING", "Trusted Spirit dp.exe installation was not found");
}

export function spiritEnvironment(env) {
  const excluded = new Set(["JIRA_TOKEN", "JIRA_SESSION_COOKIE", "JIRA_ATL_TOKEN", "T_JIRA_LEGACY_SESSION_COOKIE", "T_JIRA_LEGACY_ATL_TOKEN", "DP_NO_WARNINGS"]);
  return { ...Object.fromEntries(Object.entries(env).filter(([name]) => !excluded.has(name.toUpperCase()))), DP_NO_WARNINGS: "true" };
}

export function runBounded(exe, argv, { env, cwd = CWD, timeout = 20_000, maxBuffer = 16 * 1024 * 1024 } = {}) {
  return new Promise((resolve, reject) => {
    try {
      const child = execFile(exe, argv, { env, cwd, shell: false, windowsHide: true, timeout, maxBuffer, encoding: "buffer" }, (err, stdout, stderr) => {
        if (!err) return resolve(stdout);
        if (err.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER") return reject(fail("JIRA_SPIRIT_OUTPUT_LIMIT", "Spirit output exceeded the configured limit"));
        if (err.killed || err.signal) return reject(fail("JIRA_SPIRIT_TIMEOUT", "Spirit read did not complete"));
        if (typeof err.code !== "number") return reject(fail("JIRA_SPIRIT_SPAWN", "Could not start Spirit"));
        // Inspect only to classify; do not expose arbitrary child output or argv.
        const diagnostic = Buffer.concat([stdout, stderr]).toString("utf8");
        if (/(?:HTTP(?: status)?|status(?: code)?)[\s:=]+403\b|\bforbidden\b|permission denied/i.test(diagnostic)) return reject(fail("JIRA_SPIRIT_FORBIDDEN", "Spirit Jira access denied", 403));
        if (/(?:HTTP(?: status)?|status(?: code)?)[\s:=]+401\b|\bunauthorized\b|authentication required|not logged in|token expired/i.test(diagnostic)) return reject(fail("JIRA_SPIRIT_AUTH", "Spirit Jira authorization required", 401));
        if (/(?:HTTP(?: status)?|status(?: code)?)[\s:=]+404\b|issue (?:does not exist|not found)/i.test(diagnostic)) return reject(fail("JIRA_SPIRIT_NOT_FOUND", "Jira issue or resource not found", 404));
        reject(fail("JIRA_SPIRIT_FAILED", "Spirit Jira read failed"));
      });
      child.stdin?.end();
      child.stdin?.on("error", () => {});
    } catch {
      reject(fail("JIRA_SPIRIT_SPAWN", "Could not start Spirit"));
    }
  });
}

// Operation-level reader: deliberately does not implement the HTTP write transport.
export class SpiritReadExecutor {
  constructor({ env = process.env, resolveExecutable = resolveSpirit, run = runBounded } = {}) {
    if (env.JIRA_BASE_URL && env.JIRA_BASE_URL !== ORIGIN) throw fail("JIRA_SPIRIT_INSTANCE", "Spirit Jira reads require the canonical jira3 instance");
    this.origin = ORIGIN;
    this.executable = resolveExecutable(env);
    this.env = spiritEnvironment(env);
    this.run = run;
  }

  async json(command, args) {
    const output = await this.run(this.executable, ["jira", command, "--jira-instance", "jira3", ...args], { env: this.env });
    try {
      return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(output).trim());
    } catch {
      throw fail("JIRA_SPIRIT_FORMAT", "Spirit returned an invalid JSON document");
    }
  }

  async readIssue(key) {
    const value = await this.json("issue", ["--key", key, "--raw"]);
    if (!object(value) || value.key !== key || !object(value.fields)) throw fail("JIRA_SPIRIT_FORMAT", "Spirit issue response did not match the requested key and fields");
    return value;
  }

  async searchPage({ jql, startAt, maxResults, fields }) {
    const value = await this.json("jql_search", ["--jql", jql, "--start-at", String(startAt), "--max-results", String(maxResults), "--only-fields", ["key", ...fields].join(",")]);
    if (!object(value) || !Array.isArray(value.issues)) throw fail("JIRA_SPIRIT_FORMAT", "Spirit search response has no issues array");
    return value;
  }
}

export function createReadExecutor(legacyFactory, { env = process.env, ...options } = {}) {
  if (env.T_JIRA_HTTP_AUTH === "managed") {
    if (env.T_JIRA_READ_EXECUTOR && env.T_JIRA_READ_EXECUTOR !== "legacy")
      throw new ManagedAuthError("JIRA_AUTH_CONFIG", "Managed HTTP mode conflicts with the explicit Spirit read executor");
    return legacyFactory();
  }
  if (env.T_JIRA_HTTP_AUTH && env.T_JIRA_HTTP_AUTH !== "manual")
    throw new ManagedAuthError("JIRA_AUTH_CONFIG", "Unsupported HTTP authentication mode");
  if (env.JIRA_PROTOCOL_TEST_MODE === "1") return legacyFactory();
  switch (env.T_JIRA_READ_EXECUTOR ?? "spirit") {
    case "spirit": return new SpiritReadExecutor({ env, ...options });
    case "legacy": return legacyFactory();
    default: throw fail("JIRA_SPIRIT_CONFIG", "Unsupported Jira read executor");
  }
}
