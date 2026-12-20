import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import {
  EXPIRES,
  assertNoStateWrites,
  authError,
  authSuccess,
  bridgeFixture,
  fixture,
  readSuccess,
  responseFor,
  routesFor,
} from "./fixtures/diagnostics-cli-harness.mjs";

test("AC7: payload exit 124 stdout is never success and a wait timeout preserves the original job_id without resubmission", (t) => {
  const f = bridgeFixture(t);

  const exit124 = responseFor(
    { ok: true, outcome: "authenticated", verified: true, expiresAt: EXPIRES },
    { exit_code: 124 }
  );
  const timedOutReceipt = f.call(
    ["doctor", "--mode", "bridge", "--issue", "LEL-9"],
    {
      routes: routesFor({ auth: exit124 }),
      stubLog: join(f.dir, "stub-124.jsonl"),
    }
  );
  assert.equal(timedOutReceipt.code, 1);
  assert.equal(timedOutReceipt.body.ok, false);
  assert.equal(timedOutReceipt.body.classification, "TIMEOUT");
  assert.equal(timedOutReceipt.body.error.code, "TIMEOUT");
  assert.equal(timedOutReceipt.body.probes[1].ok, false);
  assert.equal(timedOutReceipt.body.probes[1].classification, "TIMEOUT");
  assert.equal(timedOutReceipt.body.probes[1].stdout_ignored, true);
  assert.equal(timedOutReceipt.body.probes[1].verified, undefined);
  assert.equal(timedOutReceipt.requests.length, 1);
  assert.equal(timedOutReceipt.requests[0].logical[1], "auth-check");
  assert.equal(timedOutReceipt.body.job_id, timedOutReceipt.requests[0].job_id);
  assert.equal(timedOutReceipt.body.next_actions[0].action, "inspect_timeout");
  assert.equal(
    timedOutReceipt.body.next_actions[0].job_id,
    timedOutReceipt.requests[0].job_id
  );

  const read124 = responseFor(
    {
      key: "LEL-9",
      completeness: { comprehensive: true },
    },
    { exit_code: 124 }
  );
  const readTimedOut = f.call(
    ["doctor", "--mode", "bridge", "--issue", "LEL-9"],
    {
      routes: routesFor({ auth: authSuccess(), read: read124 }),
      stubLog: join(f.dir, "stub-read-124.jsonl"),
    }
  );
  assert.equal(readTimedOut.code, 1);
  assert.equal(readTimedOut.body.classification, "TIMEOUT");
  assert.deepEqual(
    readTimedOut.body.probes.map((p) => [p.step, p.ok]),
    [
      ["binding", true],
      ["auth_check", true],
      ["safe_read", false],
    ]
  );
  assert.equal(readTimedOut.body.probes[2].stdout_ignored, true);

  const waitTimeout = {
    exit: 3,
    body: {
      ok: false,
      outcome: "timeout",
      error: {
        code: "bridge_wait_timeout",
        message: "Signed bridge wait expired; the job outcome stays unknown",
      },
    },
  };
  const stubLog = join(f.dir, "stub-timeout.jsonl");
  const timedOutWait = f.call(
    ["doctor", "--mode", "bridge", "--issue", "LEL-9"],
    {
      routes: routesFor({ auth: waitTimeout }),
      stubLog,
    }
  );
  assert.equal(timedOutWait.code, 1);
  assert.equal(timedOutWait.body.ok, false);
  assert.equal(timedOutWait.body.classification, "TIMEOUT");
  const originalJobId = timedOutWait.requests[0].job_id;
  assert.match(originalJobId, /^[0-9a-f]{32}$/);
  assert.equal(timedOutWait.body.job_id, originalJobId);
  assert.equal(timedOutWait.body.probes[1].job_id, originalJobId);
  const fetchAction = timedOutWait.body.next_actions[0];
  assert.equal(fetchAction.kind, "fetch");
  assert.equal(fetchAction.job_id, originalJobId);
  assert.equal(fetchAction.resubmit, false);
  assert.ok(fetchAction.argv.includes("--job-id"));
  assert.equal(
    fetchAction.argv[fetchAction.argv.indexOf("--job-id") + 1],
    originalJobId
  );

  const recovered = f.call(
    [
      "doctor",
      "--mode",
      "bridge",
      "--issue",
      "LEL-9",
      "--job-id",
      originalJobId,
    ],
    {
      routes: routesFor({ auth: authSuccess(), fetch: authSuccess() }),
      stubLog,
      clearStubLog: false,
    }
  );
  assert.equal(recovered.code, 0);
  assert.equal(recovered.body.ok, true);
  assert.equal(recovered.body.job_id, originalJobId);
  assert.equal(recovered.body.probes[1].step, "auth_check");
  assert.equal(recovered.body.probes[1].classification, "AUTHENTICATED");
  assert.equal(recovered.body.probes[1].job_id, originalJobId);
  assert.deepEqual(
    recovered.requests.map((request) => [request.action, request.job_id]),
    [
      ["run", originalJobId],
      ["fetch", originalJobId],
    ]
  );
  assert.equal(
    recovered.requests.filter((request) => request.action === "run").length,
    1
  );
  assert.equal(
    recovered.requests.some((request) =>
      request.logical.includes("read-fields")
    ),
    false
  );
});

test("local managed probe fails closed on a missing profile with a safe Lenovo configuration action", (t) => {
  const f = fixture(t);
  const result = f.call(["doctor", "--mode", "lenovo-local"]);
  assert.equal(result.code, 1);
  assert.equal(result.body.command, "doctor");
  assert.equal(result.body.mode, "lenovo-local");
  assert.equal(result.body.classification, "AUTH_CONFIG");
  assert.equal(result.body.probes[0].step, "binding");
  assert.equal(result.body.probes[0].ok, false);
  assert.equal(result.body.probes[0].classification, "AUTH_CONFIG");
  assert.equal(result.body.next_actions[0].kind, "operator");
  assert.equal(result.body.next_actions[0].action, "configure_auth");
  assert.equal(result.body.next_actions[0].where, "lenovo");
  assert.equal(result.stdout.includes("missing-profile.json"), false);
  assert.equal(existsSync(f.env.T_JIRA_BRIDGE_STATE_DIR), false);
});
