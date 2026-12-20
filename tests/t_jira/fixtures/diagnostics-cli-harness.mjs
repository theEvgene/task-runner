import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";

export const CLI = fileURLToPath(
  new URL("../../../scripts/t-jira.mjs", import.meta.url)
);
export const STUB = fileURLToPath(
  new URL("./stub-bridge-sequence.mjs", import.meta.url)
);
export const EXPIRES = 1893456000000;

export function envFor(dir, extra = {}) {
  return {
    ...process.env,
    LOCALAPPDATA: join(dir, "localappdata"),
    T_JIRA_HTTP_AUTH: "managed",
    T_JIRA_AUTH_CONFIG: join(dir, "missing-profile.json"),
    T_JIRA_LOCAL: "0",
    JIRA_PROTOCOL_TEST_MODE: "0",
    T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
    T_JIRA_STATE_DIR: join(dir, "operations"),
    T_JIRA_BRIDGE_STATE_DIR: join(dir, "bridge-state"),
    JIRA_SESSION_COOKIE: "JSESSIONID=synthetic-secret",
    T_JIRA_LEGACY_SESSION_COOKIE: "JSESSIONID=synthetic-secret",
    ...extra,
  };
}

export function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-diagnostics-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = envFor(dir);
  const call = (args, extra = {}) => {
    const result = spawnSync(process.execPath, [CLI, ...args], {
      env: { ...env, ...extra },
      encoding: "utf8",
      timeout: 30000,
    });
    assert.equal(result.error, undefined);
    const combined = result.stdout + result.stderr;
    assert.ok(!combined.includes("synthetic-secret"));
    let body;
    try {
      body = JSON.parse(result.stdout);
    } catch {
      assert.fail(`CLI did not emit JSON: ${result.stdout}\n${result.stderr}`);
    }
    return {
      code: result.status,
      body,
      stdout: result.stdout,
      stderr: result.stderr,
    };
  };
  return { dir, env, call };
}

export function responseFor(receipt, options = {}) {
  const {
    exit_code = 0,
    exit = 0,
    payload = {},
    stdout = JSON.stringify(receipt),
  } = options;
  return {
    exit,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: {
        id: "__JOB_ID__",
        status: "completed",
        exit_code,
        stdout,
        stderr: "",
        timed_out: false,
        output_truncated: false,
        ...payload,
      },
    },
  };
}

export function authSuccess() {
  return responseFor({
    ok: true,
    outcome: "authenticated",
    verified: true,
    expiresAt: EXPIRES,
  });
}

export function authError(error, options = {}) {
  return responseFor({ ok: false, error }, { exit_code: 1, ...options });
}

export function readSuccess(issue) {
  return responseFor({
    schema: "jira-protocol-result/2",
    operation: "read-fields",
    key: issue,
    requested: ["summary", "status"],
    fields: {
      summary: { state: "value", value: "Fixture summary" },
      status: { state: "value", value: "New" },
    },
    completeness: {
      comprehensive: true,
      categories: {
        summary: { status: "complete" },
        status: { status: "complete" },
      },
      gaps: [],
    },
  });
}

export function routesFor({ auth, read, issue = "LEL-1", fetch }) {
  return {
    run: {
      "auth-check": auth,
      ...(read ? { "read-fields": read } : {}),
    },
    fetch: { default: fetch ?? auth },
  };
}

export function bridgeFixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-diagnostics-bridge-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const configPath = join(dir, "bridge.json");
  const routesPath = join(dir, "routes.json");
  const stages = {
    queueDir: join(dir, "queue"),
    logPath: join(dir, "logs", "t-jira.jsonl"),
    stateDir: join(dir, "operations"),
    bridgeStateDir: join(dir, "bridge-state"),
    profilePath: join(dir, "missing-profile.json"),
  };
  writeFileSync(
    configPath,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: stages.queueDir,
      key_file: join(dir, "key.bin"),
      key_format: "raw",
      dell_python: process.execPath,
      lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
      jira_instance: "jira3.tcsbank.ru",
      wait_seconds: 1,
      poll_seconds: 0.1,
    })
  );
  const env = envFor(dir, {
    T_JIRA_BRIDGE_CONFIG: configPath,
    T_JIRA_BRIDGE_HELPER: STUB,
    T_JIRA_BRIDGE_STATE_DIR: stages.bridgeStateDir,
    T_JIRA_STATE_DIR: stages.stateDir,
    T_JIRA_LOG_FILE: stages.logPath,
  });
  const call = (
    args,
    {
      routes,
      env: extraEnv = {},
      stubLog = join(dir, "stub.jsonl"),
      clearStubLog = true,
    } = {}
  ) => {
    if (clearStubLog) rmSync(stubLog, { force: true });
    writeFileSync(
      routesPath,
      JSON.stringify(
        routes ?? routesFor({ auth: authSuccess(), read: readSuccess("LEL-1") })
      )
    );
    const result = spawnSync(process.execPath, [CLI, ...args], {
      env: {
        ...env,
        STUB_ROUTES_FILE: routesPath,
        STUB_LOG: stubLog,
        ...extraEnv,
      },
      encoding: "utf8",
      timeout: 30000,
    });
    assert.equal(result.error, undefined);
    const combined = result.stdout + result.stderr;
    assert.ok(!combined.includes("synthetic-secret"));
    let body;
    try {
      body = JSON.parse(result.stdout);
    } catch {
      assert.fail(`CLI did not emit JSON: ${result.stdout}\n${result.stderr}`);
    }
    const requests = existsSync(stubLog)
      ? readFileSync(stubLog, "utf8")
          .trim()
          .split("\n")
          .filter(Boolean)
          .map((line) => JSON.parse(line))
      : [];
    return {
      code: result.status,
      body,
      stdout: result.stdout,
      stderr: result.stderr,
      requests,
      stubLog,
    };
  };
  return { dir, configPath, stages, env, call };
}

export function assertNoStateWrites(f) {
  assert.equal(existsSync(f.stages.queueDir), false);
  assert.equal(existsSync(f.stages.logPath), false);
  assert.equal(existsSync(f.stages.stateDir), false);
  assert.equal(existsSync(f.stages.bridgeStateDir), false);
  assert.equal(existsSync(f.stages.profilePath), false);
}
