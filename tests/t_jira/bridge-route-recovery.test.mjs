import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

import { readRecord } from "../../scripts/t_jira/bridge-state.mjs";
import {
  READ_RECEIPT,
  TIMEOUT,
  found,
  run,
  setup,
} from "./fixtures/bridge-route-harness.mjs";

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
      ["--mode", "bridge", "confirm", "--op-id", opId, "--digest", "d124"],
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

test("managed auth receipt claiming success with a non-zero non-timeout exit fails with an explanatory reason", (t) => {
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
  const env = ctx.env(found(receipt, 5));
  const res = run(["--mode", "bridge", "auth-check"], env);
  assert.equal(res.status, 1, res.stdout);
  assert.equal(res.json.mode, "bridge");
  assert.match(res.json.job_id, /^[0-9a-f]{32}$/);
  assert.equal(
    res.json.error,
    undefined,
    "a non-timeout exit is not a timeout"
  );
  assert.deepEqual(
    ctx.requests().map((request) => request.action),
    ["run"],
    "a non-zero auth exit is not retried"
  );
  const log = JSON.parse(readFileSync(env.T_JIRA_LOG_FILE, "utf8").trim());
  assert.equal(log.status, "error");
  assert.equal(log.exit_code, 1);
  assert.equal(log.error_code, "RUNTIME_ERROR");
  assert.equal(
    log.error_reason,
    "Lenovo auth command exited non-zero despite a successful receipt"
  );
});
