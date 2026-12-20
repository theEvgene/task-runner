import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { readRecord } from "../../scripts/t_jira/bridge-state.mjs";
import { requestDigest } from "../../scripts/t_jira/bridge-argv.mjs";

const cli = "scripts/t-jira.mjs";
const stub = join(
  process.cwd(),
  "tests",
  "t_jira",
  "fixtures",
  "stub-bridge.mjs"
);

const READ_RECEIPT = {
  schema: "jira-protocol-result/2",
  operation: "read-fields",
  key: "LEL-9",
  requested: ["summary"],
  fields: { summary: { state: "value", value: "Fixture" } },
  completeness: { comprehensive: true, truncated: false },
};

function payload(receipt, exitCode = 0, extra = {}) {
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

function found(receipt, exitCode = 0, extra = {}) {
  return {
    exit: 0,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: payload(receipt, exitCode, extra),
    },
  };
}

const TIMEOUT = {
  exit: 3,
  body: {
    ok: false,
    outcome: "timeout",
    error: { code: "bridge_wait_timeout", message: "expired" },
  },
};

function setup(t, { shared = false, config = {} } = {}) {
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

test("bridge read returns the Lenovo receipt, canonical link, and signed job id", (t) => {
  const ctx = setup(t);
  const env = ctx.env(found(READ_RECEIPT), {
    JIRA_SESSION_COOKIE: "super-secret-cookie-value",
  });
  const res = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
    ],
    env
  );
  assert.equal(res.status, 0, res.stderr || res.stdout);
  assert.equal(res.json.mode, "bridge");
  assert.equal(res.json.key, "LEL-9");
  assert.match(res.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(
    res.json.links.issue.url,
    "https://jira3.tcsbank.ru/browse/LEL-9"
  );
  const [request] = ctx.requests();
  assert.equal(request.action, "run");
  assert.equal(request.cwd, "C:\\lenovo\\skills\\t-jira");
  assert.deepEqual(request.logical, [
    "C:\\lenovo\\skills\\t-jira\\scripts\\resolve.ps1",
    "read-fields",
    "--issue",
    "LEL-9",
    "--fields",
    "summary",
    "--mode",
    "lenovo-local",
  ]);
  assert.ok(
    !JSON.stringify({ request, out: res.stdout }).includes(
      "super-secret-cookie-value"
    )
  );
});

test("auto mode ignores an inherited stale cookie", (t) => {
  const ctx = setup(t);
  const res = run(
    [
      "--mode",
      "auto",
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
    ],
    ctx.env(found(READ_RECEIPT), {
      JIRA_PROTOCOL_TEST_MODE: "",
      T_JIRA_LOCAL: "",
      JIRA_SESSION_COOKIE: "JSESSIONID=synthetic-stale",
    })
  );
  assert.equal(res.status, 0, res.stdout);
  assert.equal(res.json.mode, "bridge");
  assert.equal(ctx.requests().length, 1);
  assert.deepEqual(ctx.requests()[0].logical.slice(-2), ["--mode", "lenovo-local"]);
  assert.ok(!JSON.stringify({ requests: ctx.requests(), stdout: res.stdout }).includes("synthetic-stale"));
});

test("session blocker survives signed receipt", (t) => {
  const ctx = setup(t);
  const receipt = {
    ok: false,
    error: { code: "JIRA_SESSION_MISSING", message: "missing" },
    hint: "restore",
    next_actions: [],
  };
  const res = run(
    ["--mode", "bridge", "read-fields", "--issue", "LEL-9", "--fields", "summary"],
    ctx.env(found(receipt, 1))
  );
  assert.equal(res.status, 1, res.stdout);
  assert.equal(res.json.mode, "bridge");
  assert.equal(res.json.error.code, receipt.error.code);
  assert.equal(res.json.hint, receipt.hint);
});

test("plan and confirm keep the original Jira op-id and cache the terminal receipt", (t) => {
  const ctx = setup(t);
  const plan = {
    op_id: "op1",
    state: "AwaitingConfirmation",
    confirmation: "digest-1",
    operation: { issueKey: "LEL-1" },
    next_actions: [],
  };
  const planArgs = [
    "--mode",
    "bridge",
    "create-subtask",
    "--op-id",
    "op1",
    "--parent",
    "LEL-1",
    "--summary",
    "Child",
  ];
  const pending = run(planArgs, ctx.env(TIMEOUT));
  assert.equal(pending.status, 1, pending.stdout);
  const first = run(
    [...planArgs, "--job-id", pending.json.job_id],
    ctx.env(found(plan))
  );
  assert.equal(first.status, 0, first.stdout);
  assert.equal(first.json.state, "AwaitingConfirmation");
  assert.equal(
    first.json.links.parent.url,
    "https://jira3.tcsbank.ru/browse/LEL-1"
  );

  const done = {
    op_id: "op1",
    state: "Completed",
    issue: { key: "LEL-30", id: 30 },
    readback: { issueTypeId: "10101" },
  };
  const confirmArgs = ["--mode", "bridge", "confirm", "--op-id", "op1", "--digest", "digest-1"];
  const second = run(confirmArgs, ctx.env(found(done)));
  assert.equal(second.status, 0, second.stdout);

  const requests = ctx.requests().filter((request) => request.action === "run");
  assert.equal(requests.length, 2);
  for (const { logical } of requests)
    assert.equal(logical[logical.indexOf("--op-id") + 1], "op1");
  const record = readRecord("op1", ctx.env({}));
  assert.equal(record.commands.confirm.status, "completed");

  const withForeignJob = run(
    [...confirmArgs, "--job-id", first.json.job_id],
    ctx.env(found(plan))
  );
  const status = run(
    ["--mode", "bridge", "status", "--op-id", "op1"],
    ctx.env(found(plan))
  );
  assert.deepEqual(
    [
      withForeignJob.status,
      withForeignJob.json.error?.code,
      status.json.state,
      status.json.job_id,
    ],
    [2, "bridge_job_mismatch", "Completed", second.json.job_id]
  );
  assert.equal(record.commands["create-subtask"].status, "completed");
  assert.equal(status.json.links?.issue?.url, "https://jira3.tcsbank.ru/browse/LEL-30");

  const replay = run(confirmArgs, ctx.env(found(done)));
  assert.equal(replay.status, 0);
  assert.equal(replay.json.resumed, true);
  assert.equal(ctx.requests().length, 3);
});

test("an unknown write is resumed through the original JOBID, never resubmitted", (t) => {
  const ctx = setup(t);
  const args = [
    "--mode",
    "bridge",
    "confirm",
    "--op-id",
    "op2",
    "--digest",
    "d2",
  ];
  const timedOut = run(args, ctx.env(TIMEOUT));
  assert.equal(timedOut.status, 1);
  assert.equal(timedOut.json.state, "Unknown");
  assert.equal(timedOut.json.op_id, "op2");
  const jobId = timedOut.json.job_id;
  assert.match(jobId, /^[0-9a-f]{32}$/);
  assert.deepEqual(
    timedOut.json.next_actions.map((action) => action.kind),
    ["status", "resume"]
  );

  const recovered = run(
    ["--mode", "bridge", "resume", "--op-id", "op2"],
    ctx.env(
      found({
        op_id: "op2",
        state: "Completed",
        readback: { key: "LEL-22" },
        next_actions: [],
      })
    )
  );
  assert.equal(recovered.status, 0, recovered.stdout);
  assert.equal(recovered.json.state, "Completed");
  assert.equal(recovered.json.recovered, true);
  assert.equal(recovered.json.job_id, jobId);
  assert.equal(
    recovered.json.links.issue.url,
    "https://jira3.tcsbank.ru/browse/LEL-22"
  );

  const actions = ctx.requests().map((request) => request.action);
  assert.deepEqual(
    actions,
    ["run", "fetch"],
    "resume must not publish a second write"
  );
  assert.equal(ctx.requests()[1].job_id, jobId);
});

test("planning 401 preserves zero-write context and is not retried", (t) => {
  const ctx = setup(t);
  const receipt = {
    ok: false,
    error: {
      code: "RUNTIME_ERROR",
      message: "unauthorized",
      httpStatus: 401,
      phase: "planning",
      mutation: "not_attempted",
    },
    next_actions: [],
  };
  const res = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      "op3",
      "--parent",
      "LEL-1",
      "--summary",
      "x",
    ],
    ctx.env(found(receipt, 1))
  );
  assert.equal(res.status, 1);
  assert.equal(res.json.error.httpStatus, 401);
  assert.equal(res.json.error.phase, "planning");
  assert.equal(res.json.error.mutation, "not_attempted");
  assert.equal(ctx.requests().length, 1);
  const record = readRecord("op3", ctx.env({}));
  assert.equal(record.commands["create-subtask"].status, "no_mutation");
});

test("repeating an unknown confirm after interruption recovers the original job id", (t) => {
  const ctx = setup(t);
  const args = [
    "--mode",
    "bridge",
    "confirm",
    "--op-id",
    "op7",
    "--digest",
    "d7",
  ];
  const first = run(args, ctx.env(TIMEOUT));
  assert.equal(first.status, 1);
  const jobId = first.json.job_id;

  const second = run(
    args,
    ctx.env(TIMEOUT, {
      STUB_RUN_RESPONSE: JSON.stringify({
        exit: 2,
        body: {
          ok: false,
          error: { code: "job_exists", message: "already published" },
        },
      }),
      STUB_FETCH_RESPONSE: JSON.stringify(
        found({ op_id: "op7", state: "Completed", next_actions: [] })
      ),
    })
  );
  assert.equal(second.status, 0, second.stdout);
  assert.equal(second.json.state, "Completed");
  assert.equal(second.json.job_id, jobId);
  const requests = ctx.requests();
  assert.deepEqual(
    requests.map((request) => request.action),
    ["run", "run", "fetch"]
  );
  assert.equal(requests[1].job_id, jobId);
  assert.equal(requests[2].job_id, jobId);
});

test("status without a pending write relays to Lenovo; job-id recovery is bound to its request", (t) => {
  const ctx = setup(t);
  const status = run(
    ["--mode", "bridge", "status", "--op-id", "op4"],
    ctx.env(
      found({
        op_id: "op4",
        state: "AwaitingConfirmation",
        operation: { args: { issueKey: "LEL-4" } },
      })
    )
  );
  assert.equal(status.status, 0, status.stdout);
  assert.equal(ctx.requests()[0].logical[1], "status");

  const unbound = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
      "--job-id",
      "b".repeat(32),
    ],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(unbound.status, 2, unbound.stdout);
  assert.equal(unbound.json.error.code, "bridge_job_unbound");
  assert.equal(
    ctx.requests().filter((request) => request.action === "fetch").length,
    0,
    "an unbound job id is refused before any signed fetch"
  );

  const read = run(
    ["--mode", "bridge", "read-fields", "--issue", "LEL-9", "--fields", "summary"],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(read.status, 0, read.stdout);
  const jobId = read.json.job_id;

  const fetched = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
      "--job-id",
      jobId,
    ],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(fetched.status, 0, fetched.stdout);
  assert.equal(fetched.json.recovered, true);
  const last = ctx.requests().at(-1);
  assert.equal(last.action, "fetch");
  assert.equal(last.job_id, jobId);
  assert.equal(last.queue_dir, join(ctx.dir, "queue"));
});

test("a stored result is never reused for a different issue, command, or op-id", (t) => {
  const ctx = setup(t);
  const read = run(
    ["--mode", "bridge", "read-fields", "--issue", "LEL-9", "--fields", "summary"],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(read.status, 0, read.stdout);
  const jobId = read.json.job_id;
  const before = ctx.requests().length;

  const otherIssue = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-22",
      "--fields",
      "summary",
      "--job-id",
      jobId,
    ],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(otherIssue.status, 2, otherIssue.stdout);
  assert.equal(otherIssue.json.error.code, "bridge_job_mismatch");
  assert.equal(otherIssue.json.ok, false);
  assert.equal(otherIssue.json.fields, undefined, "no receipt fields leak");

  const asConfirm = run(
    [
      "--mode",
      "bridge",
      "confirm",
      "--op-id",
      "never-planned",
      "--digest",
      "unrelated",
      "--job-id",
      jobId,
    ],
    ctx.env(found({ op_id: "never-planned", state: "Completed" }))
  );
  assert.equal(asConfirm.status, 2, asConfirm.stdout);
  assert.equal(asConfirm.json.error.code, "bridge_job_mismatch");
  assert.equal(asConfirm.json.state, undefined);

  const requests = ctx.requests().slice(before);
  assert.ok(
    requests.every((request) => request.action === "fetch"),
    "a refused recovery performs no new submission"
  );
});

test("an unknown confirm is never resubmitted after the route changes", (t) => {
  const ctx = setup(t);
  const args = [
    "--mode",
    "bridge",
    "confirm",
    "--op-id",
    "route-case",
    "--digest",
    "digest-1",
  ];
  const first = run(args, ctx.env(TIMEOUT));
  assert.equal(first.status, 1, first.stdout);
  assert.equal(first.json.state, "Unknown");
  const originalJob = first.json.job_id;
  assert.match(originalJob, /^[0-9a-f]{32}$/);

  ctx.writeConfig({ queue_dir: join(ctx.dir, "queue-b") });
  const second = run(args, ctx.env(TIMEOUT));
  assert.equal(second.status, 2, second.stdout);
  assert.equal(second.json.error.code, "bridge_route_changed");
  assert.equal(second.json.error.details.job_id, originalJob);
  const runs = ctx.requests().filter((request) => request.action === "run");
  assert.equal(runs.length, 1, "no second signed job on the new queue");
  assert.equal(runs[0].queue_dir, join(ctx.dir, "queue"));

  const resumed = run(
    ["--mode", "bridge", "resume", "--op-id", "route-case"],
    ctx.env(found({ op_id: "route-case", state: "Completed", next_actions: [] }))
  );
  assert.equal(resumed.status, 0, resumed.stdout);
  assert.equal(resumed.json.recovered, true);
  assert.equal(resumed.json.job_id, originalJob);
  const recovered = ctx.requests().at(-1);
  assert.equal(recovered.action, "fetch");
  assert.equal(recovered.queue_dir, join(ctx.dir, "queue"));
  assert.equal(
    ctx.requests().filter((request) => request.action === "run").length,
    1,
    "recovery reuses the original job instead of publishing"
  );
});

test("a named Jira instance yields the canonical host link in a signed readback", (t) => {
  const ctx = setup(t, { config: { jira_instance: "jira3" } });
  const res = run(
    ["--mode", "bridge", "read-fields", "--issue", "LEL-9", "--fields", "summary"],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(res.status, 0, res.stderr || res.stdout);
  assert.equal(
    res.json.links.issue.url,
    "https://jira3.tcsbank.ru/browse/LEL-9"
  );
  assert.equal(
    ctx.requests()[0].logical[0],
    "C:\\lenovo\\skills\\t-jira\\scripts\\resolve.ps1"
  );
});

test("a record written before route binding replays its receipt but never resubmits", (t) => {
  const ctx = setup(t);
  const opsDir = join(ctx.dir, "bridge-state", "ops");
  mkdirSync(opsDir, { recursive: true });
  const digest = requestDigest("confirm", {
    "op-id": "legacy",
    digest: "d1",
  });
  const writeLegacy = (confirm) =>
    writeFileSync(
      join(opsDir, "legacy.json"),
      JSON.stringify({
        schema: "t-jira-bridge-op/1",
        op_id: "legacy",
        commands: { confirm },
      })
    );

  writeLegacy({
    op_id: "legacy",
    command: "confirm",
    digest,
    job_id: "a".repeat(32),
    status: "unknown",
    issue_key: null,
  });
  const refused = run(
    ["--mode", "bridge", "confirm", "--op-id", "legacy", "--digest", "d1"],
    ctx.env(TIMEOUT)
  );
  assert.equal(refused.status, 2, refused.stdout);
  assert.equal(refused.json.error.code, "bridge_route_unverified");
  assert.equal(ctx.requests().length, 0, "no new submission on an unverified route");

  const status = run(
    ["--mode", "bridge", "status", "--op-id", "legacy"],
    ctx.env(found({ op_id: "legacy", state: "Completed", next_actions: [] }))
  );
  assert.equal(status.status, 0, status.stdout);
  assert.equal(ctx.requests().at(-1).action, "fetch");
  assert.equal(ctx.requests().at(-1).job_id, "a".repeat(32));

  writeLegacy({
    op_id: "legacy",
    command: "confirm",
    digest,
    job_id: "a".repeat(32),
    status: "completed",
    issue_key: null,
    result: {
      body: { ok: true, state: "Completed", op_id: "legacy" },
      exitCode: 0,
      state: "Completed",
      errorCode: null,
      errorReason: null,
    },
  });
  const replayed = run(
    ["--mode", "bridge", "confirm", "--op-id", "legacy", "--digest", "d1"],
    ctx.env(TIMEOUT)
  );
  assert.equal(replayed.status, 0, replayed.stdout);
  assert.equal(replayed.json.resumed, true);
  assert.equal(ctx.requests().length, 1, "a cached receipt replays without a job");
});

test("unsafe values are carried, file inputs are staged, and staging needs both shared dirs", (t) => {
  const ctx = setup(t, { shared: true });
  const terms = '["alpha","beta"]';
  const search = run(
    [
      "--mode",
      "bridge",
      "search",
      "--instance",
      "jira3",
      "--project",
      "LEL",
      "--terms",
      terms,
    ],
    ctx.env(
      found({ results: [{ key: "LEL-1", completeness: { complete: true } }] })
    )
  );
  assert.equal(search.status, 0, search.stdout);
  const request = ctx.requests()[0];
  assert.equal(request.parts_has_env, true);
  assert.equal(request.logical[request.logical.indexOf("--terms") + 1], terms);

  const input = join(ctx.dir, "subtasks.json");
  writeFileSync(input, JSON.stringify([{ summary: "Child" }]));
  const planned = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      "op5",
      "--parent",
      "LEL-1",
      "--file",
      input,
    ],
    ctx.env(
      found({
        op_id: "op5",
        state: "AwaitingConfirmation",
        confirmation: "d5",
        next_actions: [],
      })
    )
  );
  assert.equal(planned.status, 0, planned.stdout);
  const stagedRequest = ctx.requests().at(-1);
  const stagedPath =
    stagedRequest.logical[stagedRequest.logical.indexOf("--file") + 1];
  assert.match(stagedPath, /^\\\\lenovo\\share\\t-jira-staging\\/);
  assert.deepEqual(readdirSync(join(ctx.sharedDell, "t-jira-staging")), []);

  const noShared = setup(t);
  const refused = run(
    [
      "--mode",
      "bridge",
      "create-subtask",
      "--op-id",
      "op6",
      "--parent",
      "LEL-1",
      "--file",
      input,
    ],
    noShared.env(found({ op_id: "op6", state: "AwaitingConfirmation" }))
  );
  assert.equal(refused.status, 2);
  assert.equal(refused.json.error.code, "input_staging_required");
  assert.equal(noShared.requests().length, 0);
});

test("missing bridge settings and bad transport flags fail closed before any job", (t) => {
  const ctx = setup(t);
  const missing = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-1",
      "--fields",
      "summary",
    ],
    ctx.env(found(READ_RECEIPT), {
      T_JIRA_BRIDGE_CONFIG: join(ctx.dir, "absent.json"),
    })
  );
  assert.equal(missing.status, 2);
  assert.equal(missing.json.error.code, "bridge_config_missing");
  assert.equal(ctx.requests().length, 0);

  const badMode = run(
    ["--mode", "sideways", "--help"],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(badMode.status, 2);
  assert.equal(badMode.json.error.code, "invalid_transport_flag");

  const jobIdInLocal = run(
    [
      "read-fields",
      "--issue",
      "LEL-1",
      "--fields",
      "summary",
      "--job-id",
      "c".repeat(32),
    ],
    ctx.env(found(READ_RECEIPT))
  );
  assert.equal(jobIdInLocal.status, 2);
  assert.equal(jobIdInLocal.json.error.code, "invalid_transport_flag");
});

test("managed auth-check relays to Lenovo and preserves auth and epoch evidence", (t) => {
  const ctx = setup(t);
  const receipt = {
    ok: true,
    outcome: "authenticated",
    verified: true,
    expiresAt: 1893456000000,
    epoch: "worker-epoch-2",
    binding: "profile-binding-digest",
    state: "Ready",
    next_actions: [],
  };
  const res = run(
    ["--mode", "bridge", "auth-check"],
    ctx.env(found(receipt), {
      JIRA_SESSION_COOKIE: "synthetic-auth-secret",
    })
  );
  assert.equal(res.status, 0, res.stderr || res.stdout);
  assert.equal(res.json.ok, true);
  assert.equal(res.json.mode, "bridge");
  assert.match(res.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(res.json.outcome, "authenticated");
  assert.equal(res.json.verified, true);
  assert.equal(res.json.expiresAt, receipt.expiresAt);
  assert.equal(res.json.epoch, receipt.epoch);
  assert.equal(res.json.binding, receipt.binding);
  assert.equal(res.json.state, "Ready");
  const request = ctx.requests()[0];
  assert.equal(request.action, "run");
  assert.deepEqual(request.logical.slice(-3), [
    "auth-check",
    "--mode",
    "lenovo-local",
  ]);
  assert.ok(
    !JSON.stringify({ request, out: res.stdout }).includes(
      "synthetic-auth-secret"
    )
  );
});

test("managed auth-check timeout keeps the original job id and fetch action", (t) => {
  const ctx = setup(t);
  const res = run(["--mode", "bridge", "auth-check"], ctx.env(TIMEOUT));
  assert.equal(res.status, 1, res.stdout);
  assert.equal(res.json.ok, false);
  assert.equal(res.json.state, "Unknown");
  assert.match(res.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(res.json.error.code, "BRIDGE_WAIT_TIMEOUT");
  assert.equal(res.json.error.mutation, "not_attempted");
  assert.deepEqual(res.json.next_actions, [
    {
      kind: "fetch",
      job_id: res.json.job_id,
      argv: ["auth-check", "--mode", "bridge", "--job-id", res.json.job_id],
    },
  ]);
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["run"]
  );
});

test("typed auth errors survive the managed route with one operator action and no retry", (t) => {
  const cases = [
    ["JIRA_AUTH_REQUIRED", {}],
    ["JIRA_AUTH_BUSY", {}],
    [
      "JIRA_AUTH_WORKER_CHANGED",
      { stage: "jira-redirect", reason: "integrity" },
    ],
  ];
  for (const [code, diagnostic] of cases) {
    const ctx = setup(t);
    const next_actions = [
      { kind: "operator", argv: ["auth-login", "--mode", "lenovo-local"] },
    ];
    const receipt = {
      ok: false,
      error: { code, message: `fixture ${code}`, ...diagnostic },
      hint: `operator guidance for ${code}`,
      next_actions,
    };
    const res = run(
      ["--mode", "bridge", "auth-check"],
      ctx.env(found(receipt, 1))
    );
    assert.equal(res.status, 1, res.stdout);
    assert.equal(res.json.ok, false);
    assert.equal(res.json.error.code, code);
    assert.equal(res.json.error.message, `fixture ${code}`);
    if (diagnostic.stage) assert.equal(res.json.error.stage, diagnostic.stage);
    if (diagnostic.reason)
      assert.equal(res.json.error.reason, diagnostic.reason);
    assert.equal(res.json.hint, receipt.hint);
    assert.deepEqual(res.json.next_actions, next_actions);
    assert.deepEqual(
      ctx.requests().map((request) => request.action),
      ["run"],
      "a typed auth failure is never retried automatically"
    );
  }
});

test("worker timeout exit 124 or timed_out is never success even with success-looking stdout", (t) => {
  const cases = [
    { exit_code: 124, timed_out: false, termination: "timeout" },
    { exit_code: 0, timed_out: true, termination: "timeout" },
  ];
  for (const [index, extra] of cases.entries()) {
    const ctx = setup(t);
    const opId = `op124-${index}`;
    const receipt = {
      ok: true,
      op_id: opId,
      state: "Completed",
      readback: { key: "LEL-124" },
      next_actions: [],
    };
    const res = run(
      [
        "--mode",
        "bridge",
        "confirm",
        "--op-id",
        opId,
        "--digest",
        "d124",
      ],
      ctx.env(found(receipt, extra.exit_code, extra))
    );
    assert.equal(res.status, 1, res.stdout);
    assert.equal(res.json.ok, false);
    assert.equal(res.json.state, "Unknown");
    assert.equal(res.json.op_id, opId);
    assert.match(res.json.job_id, /^[0-9a-f]{32}$/);
    assert.equal(res.json.error.code, "BRIDGE_JOB_TIMEOUT");
    assert.equal(res.json.error.mutation, "unknown");
    assert.equal(res.json.error.details.job_id, res.json.job_id);
    assert.equal(res.json.readback, undefined, "no partial success receipt");
    assert.deepEqual(
      res.json.next_actions.map((action) => action.kind),
      ["status", "resume"]
    );
    assert.equal(ctx.requests().length, 1);
    const record = readRecord(opId, ctx.env({}));
    assert.equal(record.commands.confirm.status, "unknown");
  }

  const ctx = setup(t);
  const read = run(
    [
      "--mode",
      "bridge",
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
    ],
    ctx.env(
      found(READ_RECEIPT, 124, {
        timed_out: false,
        termination: "timeout",
      })
    )
  );
  assert.equal(read.status, 1, read.stdout);
  assert.equal(read.json.ok, false);
  assert.equal(read.json.state, "Unknown");
  assert.match(read.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(read.json.error.code, "BRIDGE_JOB_TIMEOUT");
  assert.equal(read.json.error.mutation, "not_attempted");
  assert.equal(read.json.key, undefined);
  assert.equal(read.json.fields, undefined);
  assert.deepEqual(
    read.json.next_actions.map((action) => action.kind),
    ["fetch"]
  );
  assert.equal(read.json.next_actions[0].job_id, read.json.job_id);
});

test("job-id worker timeout keeps the original job id and strips success fields", (t) => {
  const ctx = setup(t);
  const readArgs = [
    "--mode",
    "bridge",
    "read-fields",
    "--issue",
    "LEL-9",
    "--fields",
    "summary",
  ];
  const first = run(readArgs, ctx.env(found(READ_RECEIPT)));
  assert.equal(first.status, 0, first.stdout);
  const jobId = first.json.job_id;
  const timeoutPayload = found(READ_RECEIPT, 124, {
    timed_out: false,
    termination: "timeout",
  });
  const fetched = run(
    [...readArgs, "--job-id", jobId],
    ctx.env(found({ ok: false }), {
      STUB_FETCH_RESPONSE: JSON.stringify(timeoutPayload),
    })
  );
  assert.equal(fetched.status, 1, fetched.stdout);
  assert.equal(fetched.json.ok, false);
  assert.equal(fetched.json.state, "Unknown");
  assert.equal(fetched.json.job_id, jobId);
  assert.equal(fetched.json.error.code, "BRIDGE_JOB_TIMEOUT");
  assert.equal(fetched.json.key, undefined);
  assert.equal(fetched.json.fields, undefined);
  assert.deepEqual(
    fetched.json.next_actions.map((action) => action.kind),
    ["fetch"]
  );
  assert.equal(fetched.json.next_actions[0].job_id, jobId);
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["run", "fetch"]
  );
});

test("pending status and resume fetch timeouts keep the original job id without a second submission", (t) => {
  for (const recovery of ["status", "resume"]) {
    const ctx = setup(t);
    const opId = `pending-${recovery}`;
    const first = run(
      ["--mode", "bridge", "confirm", "--op-id", opId, "--digest", "d-pending"],
      ctx.env(TIMEOUT)
    );
    assert.equal(first.status, 1, first.stdout);
    const jobId = first.json.job_id;
    const recovered = run(
      ["--mode", "bridge", recovery, "--op-id", opId],
      ctx.env(TIMEOUT, {
        STUB_FETCH_RESPONSE: JSON.stringify(TIMEOUT),
      })
    );
    assert.equal(recovered.status, 1, `${recovery}: ${recovered.stdout}`);
    assert.equal(recovered.json.ok, false);
    assert.equal(recovered.json.state, "Unknown");
    assert.equal(recovered.json.op_id, opId);
    assert.equal(recovered.json.job_id, jobId);
    assert.equal(recovered.json.error.code, "BRIDGE_WAIT_TIMEOUT");
    assert.equal(recovered.json.error.mutation, "unknown");
    assert.deepEqual(
      recovered.json.next_actions.map((action) => action.kind),
      ["status", "resume"]
    );
    assert.deepEqual(
      ctx.requests().map((request) => request.action),
      ["run", "fetch"],
      `${recovery} must re-read the original job instead of publishing again`
    );
    assert.equal(ctx.requests()[1].job_id, jobId);
  }
});

test("pending fetch failure never falls through to another signed job", (t) => {
  const ctx = setup(t);
  const first = run(
    ["--mode", "bridge", "confirm", "--op-id", "fetch-fail", "--digest", "d1"],
    ctx.env(TIMEOUT)
  );
  assert.equal(first.status, 1);
  const jobId = first.json.job_id;
  const status = run(
    ["--mode", "bridge", "status", "--op-id", "fetch-fail"],
    ctx.env(TIMEOUT, {
      STUB_FETCH_RESPONSE: JSON.stringify({
        exit: 2,
        body: {
          ok: false,
          error: { code: "bridge_error", message: "fixture read failed" },
        },
      }),
    })
  );
  assert.equal(status.status, 2, status.stdout);
  assert.equal(status.json.error.code, "bridge_fetch_failed");
  assert.equal(status.json.error.details.job_id, jobId);
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["run", "fetch"]
  );
});

test("explicit job-id wait timeout returns the original job id and never publishes another job", (t) => {
  const ctx = setup(t);
  const readArgs = [
    "--mode",
    "bridge",
    "read-fields",
    "--issue",
    "LEL-9",
    "--fields",
    "summary",
  ];
  const first = run(readArgs, ctx.env(found(READ_RECEIPT)));
  assert.equal(first.status, 0, first.stdout);
  const jobId = first.json.job_id;
  const fetched = run(
    [...readArgs, "--job-id", jobId],
    ctx.env(found(READ_RECEIPT), {
      STUB_FETCH_RESPONSE: JSON.stringify(TIMEOUT),
    })
  );
  assert.equal(fetched.status, 1, fetched.stdout);
  assert.equal(fetched.json.ok, false);
  assert.equal(fetched.json.state, "Unknown");
  assert.equal(fetched.json.job_id, jobId);
  assert.equal(fetched.json.error.code, "BRIDGE_WAIT_TIMEOUT");
  assert.equal(fetched.json.error.mutation, "not_attempted");
  assert.deepEqual(fetched.json.next_actions, [
    {
      kind: "fetch",
      job_id: jobId,
      argv: [...readArgs.slice(2), "--mode", "bridge", "--job-id", jobId],
    },
  ]);
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["run", "fetch"]
  );
  assert.equal(ctx.requests()[1].job_id, jobId);
});

test("response loss after a write returns unknown with the original job id and same-id recovery", (t) => {
  const ctx = setup(t);
  const helper = join(ctx.dir, "lost-output-helper.mjs");
  const lostLog = join(ctx.dir, "lost.jsonl");
  writeFileSync(
    helper,
    `#!/usr/bin/env node
import { appendFileSync } from "node:fs";
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
appendFileSync(
  process.env.LOST_LOG,
  JSON.stringify({ action: request.action, job_id: request.job_id ?? null }) + "\\n"
);
process.stdout.write("not-json\\n");
`
  );
  const opId = "lost-write";
  const args = [
    "--mode",
    "bridge",
    "confirm",
    "--op-id",
    opId,
    "--digest",
    "d-lost",
  ];
  const lost = run(
    args,
    ctx.env(found({ ok: false }), {
      T_JIRA_BRIDGE_HELPER: helper,
      LOST_LOG: lostLog,
    })
  );
  assert.equal(lost.status, 1, lost.stdout);
  assert.equal(lost.json.ok, false);
  assert.equal(lost.json.state, "Unknown");
  assert.equal(lost.json.op_id, opId);
  assert.match(lost.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(lost.json.error.code, "BRIDGE_RESPONSE_LOST");
  assert.equal(lost.json.error.mutation, "unknown");
  assert.equal(lost.json.error.details.job_id, lost.json.job_id);
  assert.deepEqual(
    lost.json.next_actions.map((action) => action.kind),
    ["status", "resume"]
  );
  const jobId = lost.json.job_id;
  const record = readRecord(opId, ctx.env({}));
  assert.equal(record.commands.confirm.status, "unknown");
  assert.equal(record.commands.confirm.job_id, jobId);
  const lostRequests = readFileSync(lostLog, "utf8")
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line));
  assert.deepEqual(lostRequests, [{ action: "run", job_id: jobId }]);

  const recovered = run(
    ["--mode", "bridge", "resume", "--op-id", opId],
    ctx.env(
      found({
        op_id: opId,
        state: "Completed",
        readback: { key: "LEL-77" },
        next_actions: [],
      })
    )
  );
  assert.equal(recovered.status, 0, recovered.stdout);
  assert.equal(recovered.json.state, "Completed");
  assert.equal(recovered.json.recovered, true);
  assert.equal(recovered.json.job_id, jobId);
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["fetch"],
    "recovery re-reads the original job and never sends a second write"
  );
  assert.equal(ctx.requests()[0].job_id, jobId);
});
