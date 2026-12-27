import assert from "node:assert/strict";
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
import { test } from "node:test";

import { loadBridgeConfig } from "../../scripts/t_jira/bridge-config.mjs";

const cli = "scripts/t-jira.mjs";

// Records the helper request fields that decide how long the signed worker may
// run (timeout_seconds) and how long Dell observes it (wait_seconds), then
// returns the scenario response supplied for this invocation.
const RECORDER = `#!/usr/bin/env node
import { appendFileSync } from "node:fs";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const parts = (request.parts ?? []).map((part) =>
  typeof part === "string" ? part : (request.env?.[part.env] ?? null)
);
appendFileSync(
  process.env.RECORDER_LOG,
  JSON.stringify({
    action: request.action,
    timeout_seconds: request.timeout_seconds ?? null,
    wait_seconds: request.wait_seconds ?? null,
    parts,
  }) + "\\n"
);
process.stdout.write(process.env.RECORDER_RESPONSE + "\\n");
process.exitCode = Number(process.env.RECORDER_EXIT ?? 0);
`;

function completed(receipt) {
  return {
    ok: true,
    job_id: "fixture",
    payload: {
      status: "completed",
      exit_code: 0,
      stdout: JSON.stringify(receipt),
      stderr: "",
      timed_out: false,
      output_truncated: false,
    },
  };
}

const TIMEOUT = {
  ok: false,
  outcome: "timeout",
  error: { code: "bridge_wait_timeout", message: "expired" },
};

function setup(t, config = {}) {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-batch-budget-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const helper = join(dir, "recorder.mjs");
  writeFileSync(helper, RECORDER);
  const sharedDell = join(dir, "shared");
  mkdirSync(sharedDell, { recursive: true });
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
      shared_dell_dir: sharedDell,
      shared_lenovo_dir: "\\\\lenovo\\share",
      ...config,
    })
  );
  const batchFile = join(dir, "batch.json");
  writeFileSync(
    batchFile,
    JSON.stringify([{ summary: "Child A" }, { summary: "Child B" }])
  );
  const log = join(dir, "requests.jsonl");
  return {
    dir,
    config: configPath,
    batchFile,
    log,
    env(response, exitCode = 0, extra = {}) {
      return {
        ...process.env,
        JIRA_SESSION_COOKIE: "",
        T_JIRA_BRIDGE_CONFIG: configPath,
        T_JIRA_BRIDGE_HELPER: helper,
        T_JIRA_BRIDGE_STATE_DIR: join(dir, "bridge-state"),
        T_JIRA_STATE_DIR: join(dir, "jira-state"),
        T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
        RECORDER_LOG: log,
        RECORDER_RESPONSE: JSON.stringify(response),
        RECORDER_EXIT: String(exitCode),
        ...extra,
      };
    },
    requests() {
      if (!existsSync(log)) return [];
      return readFileSync(log, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => JSON.parse(line));
    },
  };
}

function run(args, env) {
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

test("non-batch commands retain the 300 s worker budget", (t) => {
  const ctx = setup(t);
  const cfg = loadBridgeConfig({
    env: { T_JIRA_BRIDGE_CONFIG: ctx.config },
  });
  assert.equal(cfg.job_timeout_seconds, 300);
  assert.equal(cfg.wait_seconds, 600);
  assert.equal(cfg.status_probe_seconds, 15);
  assert.equal(cfg.poll_seconds, undefined);
  assert.equal(cfg.max_output_bytes, 262144);
  const single = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      "single",
      "--parent",
      "LEL-1",
      "--summary",
      "Child",
    ],
    ctx.env(completed({ op_id: "single", state: "AwaitingConfirmation" }))
  );
  assert.equal(single.status, 0, single.stderr || single.stdout);
  assert.equal(ctx.requests()[0].timeout_seconds, 300);
});

test("batch planning and confirm both submit the 600 s worker budget", (t) => {
  const ctx = setup(t);
  const plan = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      "op1",
      "--parent",
      "LEL-1",
      "--file",
      ctx.batchFile,
    ],
    ctx.env(
      completed({
        op_id: "op1",
        state: "AwaitingConfirmation",
        confirmation: "digest-1",
      })
    )
  );
  assert.equal(plan.status, 0, plan.stderr || plan.stdout);

  const confirm = run(
    ["--mode", "bridge", "confirm", "--op-id", "op1", "--digest", "digest-1"],
    ctx.env(completed({ op_id: "op1", state: "Completed" }))
  );
  assert.equal(confirm.status, 0, confirm.stderr || confirm.stdout);

  const [planned, confirmed] = ctx.requests();
  assert.equal(planned.action, "run");
  assert.ok(planned.parts.includes("create-subtask"));
  assert.equal(planned.timeout_seconds, 600);
  assert.equal(planned.wait_seconds, 600);
  assert.equal(confirmed.action, "run");
  assert.ok(confirmed.parts.includes("confirm"));
  assert.equal(confirmed.timeout_seconds, 600);
  assert.equal(confirmed.wait_seconds, 600);
});

function planBatch(ctx, opId) {
  const result = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      opId,
      "--parent",
      "LEL-1",
      "--file",
      ctx.batchFile,
    ],
    ctx.env(completed({ op_id: opId, state: "AwaitingConfirmation" }))
  );
  assert.equal(result.status, 0, result.stderr || result.stdout);
}

test("empty timeout retains the batch default for plan and reconciliation", (t) => {
  const ctx = setup(t, { job_timeout_seconds: "" });
  planBatch(ctx, "reconcile");
  const resumed = run(
    ["--mode", "bridge", "resume", "--op-id", "reconcile"],
    ctx.env(completed({ op_id: "reconcile", state: "Completed" }))
  );
  assert.equal(resumed.status, 0, resumed.stderr || resumed.stdout);
  const requests = ctx.requests();
  assert.deepEqual(
    requests.map((r) => r.action),
    ["run", "run"]
  );
  assert.ok(requests[1].parts.includes("resume"));
  assert.deepEqual(
    requests.map((r) => r.timeout_seconds),
    [600, 600]
  );
});

test("an unknown batch confirm recovers the same job within the same wait budget", (t) => {
  const ctx = setup(t);
  planBatch(ctx, "op2");
  const args = [
    "--mode",
    "bridge",
    "confirm",
    "--op-id",
    "op2",
    "--digest",
    "digest-2",
  ];
  const pending = run(args, ctx.env(TIMEOUT, 3));
  assert.equal(pending.status, 1, pending.stderr || pending.stdout);
  assert.equal(pending.json.state, "Unknown");
  const jobId = pending.json.job_id;

  const resumed = run(
    ["--mode", "bridge", "resume", "--op-id", "op2"],
    ctx.env(completed({ op_id: "op2", state: "Completed" }))
  );
  assert.equal(resumed.status, 0, resumed.stderr || resumed.stdout);
  assert.equal(resumed.json.state, "Completed");
  assert.equal(resumed.json.job_id, jobId);

  const requests = ctx.requests().slice(1);
  assert.deepEqual(
    requests.map((request) => request.action),
    ["run", "fetch"],
    "resume must read the original job, not publish another write"
  );
  assert.equal(requests[0].timeout_seconds, 600);
  assert.equal(requests[0].wait_seconds, 600);
  assert.equal(requests[1].timeout_seconds, null);
  assert.equal(requests[1].wait_seconds, 600);
});

test("explicit job and wait limits stay authoritative inside the 1..600 bound", (t) => {
  const ctx = setup(t, {
    wait_seconds: 120,
    poll_seconds: 7,
    status_probe_seconds: 3,
    job_timeout_seconds: 240,
    max_output_bytes: 4096,
  });
  const cfg = loadBridgeConfig({
    env: { T_JIRA_BRIDGE_CONFIG: ctx.config },
  });
  assert.equal(cfg.wait_seconds, 120);
  assert.equal(cfg.job_timeout_seconds, 240);
  assert.equal(cfg.poll_seconds, 7);
  assert.equal(cfg.status_probe_seconds, 3);
  assert.equal(cfg.max_output_bytes, 4096);

  planBatch(ctx, "op3");
  const res = run(
    ["--mode", "bridge", "confirm", "--op-id", "op3", "--digest", "digest-3"],
    ctx.env(completed({ op_id: "op3", state: "Completed" }))
  );
  assert.equal(res.status, 0, res.stderr || res.stdout);
  const [, request] = ctx.requests();
  assert.equal(request.timeout_seconds, 240);
  assert.equal(request.wait_seconds, 120);
});

test("the worker budget stays bounded at 1..600 seconds", (t) => {
  const ctx = setup(t);
  const write = (overrides) => {
    writeFileSync(
      ctx.config,
      JSON.stringify({
        ...JSON.parse(readFileSync(ctx.config, "utf8")),
        ...overrides,
      })
    );
  };
  for (const good of [1, 599, 600]) {
    write({ job_timeout_seconds: good });
    const cfg = loadBridgeConfig({
      env: { T_JIRA_BRIDGE_CONFIG: ctx.config },
    });
    assert.equal(cfg.job_timeout_seconds, good);
  }
  for (const bad of [0, 601, 3600]) {
    write({ job_timeout_seconds: bad });
    assert.throws(
      () => loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: ctx.config } }),
      (error) => error.code === "bridge_config_invalid"
    );
  }
});
