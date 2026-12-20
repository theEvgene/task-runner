import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const cli = "scripts/t-jira.mjs";
const stub = join(
  process.cwd(),
  "tests",
  "t_jira",
  "fixtures",
  "stub-bridge.mjs"
);

export const READ_RECEIPT = {
  schema: "jira-protocol-result/2",
  operation: "read-fields",
  key: "LEL-9",
  requested: ["summary"],
  fields: { summary: { state: "value", value: "Fixture" } },
  completeness: { comprehensive: true, truncated: false },
};

export function payload(receipt, exitCode = 0, extra = {}) {
  return {
    id: "__JOB_ID__",
    status: "completed",
    exit_code: exitCode,
    stdout: JSON.stringify(receipt),
    stderr: "",
    timed_out: false,
    output_truncated: false,
    ...extra,
  };
}

export function found(receipt, exitCode = 0, extra = {}) {
  return {
    exit: 0,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: payload(receipt, exitCode, extra),
    },
  };
}

export const TIMEOUT = {
  exit: 3,
  body: {
    ok: false,
    outcome: "timeout",
    error: { code: "bridge_wait_timeout", message: "expired" },
  },
};

export function setup(t, { shared = false, config = {} } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-bridge-route-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const sharedDell = join(dir, "shared-dell");
  const sharedLenovo = "\\\\lenovo\\share";
  if (shared) mkdirSync(sharedDell, { recursive: true });
  const configPath = join(dir, "lan-bridge.json");
  writeFileSync(
    configPath,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: join(dir, "queue"),
      key_file: join(dir, "key.bin"),
      key_format: "raw",
      dell_python: process.execPath,
      lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
      jira_instance: "jira3.tcsbank.ru",
      wait_seconds: 1,
      poll_seconds: 0.1,
      ...(shared
        ? { shared_dell_dir: sharedDell, shared_lenovo_dir: sharedLenovo }
        : {}),
      ...config,
    })
  );
  return {
    dir,
    config: configPath,
    sharedDell,
    writeConfig(patch) {
      const current = JSON.parse(readFileSync(configPath, "utf8"));
      writeFileSync(configPath, JSON.stringify({ ...current, ...patch }));
    },
    env(response, extra = {}) {
      return {
        ...process.env,
        JIRA_SESSION_COOKIE: "",
        T_JIRA_BRIDGE_CONFIG: configPath,
        T_JIRA_BRIDGE_HELPER: stub,
        T_JIRA_BRIDGE_STATE_DIR: join(dir, "bridge-state"),
        T_JIRA_STATE_DIR: join(dir, "jira-state"),
        T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
        STUB_LOG: join(dir, "stub.jsonl"),
        STUB_RESPONSE: JSON.stringify(response),
        ...extra,
      };
    },
    requests() {
      const path = join(dir, "stub.jsonl");
      if (!existsSync(path)) return [];
      return readFileSync(path, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => JSON.parse(line));
    },
  };
}

export function run(args, env) {
  const result = spawnSync(process.execPath, [cli, ...args], {
    encoding: "utf8",
    env,
  });
  let json = null;
  try {
    json = JSON.parse(result.stdout);
  } catch {}
  return {
    status: result.status,
    stdout: result.stdout,
    stderr: result.stderr,
    json,
  };
}
