import assert from "node:assert/strict";
import { join, resolve } from "node:path";
import test from "node:test";
import {
  applyWorkerHandoff,
  handoffToken,
} from "../../scripts/two_host_rollout/worker-handoff.mjs";
import {
  requestedHandoff,
  verifiedHandoff,
} from "../../scripts/two_host_rollout/worker-handoff-contract.mjs";

const checkout = resolve("fixture-checkout");
const target = "a".repeat(40);
const token = "b".repeat(32);
const jobId = "c".repeat(32);
const expected = { target, checkout, token, jobId };
function evidence() {
  return {
    schema: "lenovo-worker-handoff/1",
    state: "scheduled",
    token,
    jobId,
    targetSha: target,
    marker: {
      state: "verified",
      checkout,
      head: target,
      path: resolve("worker-revision.json"),
    },
    shortcuts: {
      schema: "lenovo-worker-shortcuts/1",
      state: "verified",
      created: ["1 - Start Worker.lnk"],
      updated: ["2 - Stop Worker.lnk"],
      unchanged: ["3 - Queue Status.lnk"],
      deleted: ["legacy.lnk"],
    },
    restart: {
      state: "scheduled",
      taskName: "task-runner-worker-restart-" + token,
      notBefore: 1005,
      expiresAt: 1025,
    },
  };
}

test("handoff only requested for latest Lenovo and exact nonce", () => {
  const refuse = (message) => {
    throw new Error(message);
  };
  assert.equal(handoffToken({}, "dell", true, refuse), undefined);
  const opts = { "--worker-handoff": token };
  assert.equal(handoffToken(opts, "lenovo", true, refuse), token);
  assert.throws(() => handoffToken(opts, "dell", true, refuse));
  assert.throws(() => handoffToken(opts, "lenovo", false, refuse));
  assert.throws(() =>
    handoffToken({ "--worker-handoff": "bad" }, "lenovo", true, refuse)
  );
  assert.equal(requestedHandoff("old signed command"), null);
  const command =
    "powershell.exe -NoProfile -NonInteractive -Command \"& 'node' '--worker-handoff' '" +
    token +
    "'\"";
  assert.equal(requestedHandoff(command), token);
  assert.throws(() => requestedHandoff(command + " unexpected"));
});

test("readback requires exact target, job, token, names and deadline", () => {
  assert.equal(verifiedHandoff(evidence(), expected), true);
  for (const mutate of [
    (e) => {
      e.jobId = token;
    },
    (e) => {
      e.token = jobId;
    },
    (e) => {
      e.marker.head = "d".repeat(40);
    },
    (e) => {
      e.marker.checkout = resolve("foreign");
    },
    (e) => {
      e.shortcuts.created.push("foreign.lnk");
    },
    (e) => {
      e.shortcuts.unchanged = [];
    },
    (e) => {
      e.restart.expiresAt += 1;
    },
    (e) => {
      e.restart.state = "restarted";
    },
    (e) => {
      e.state = "partial";
    },
  ]) {
    const row = evidence();
    mutate(row);
    assert.equal(verifiedHandoff(row, expected), false);
  }
});

test("execute post-update checkout script with strict receipt and exit", () => {
  let calls = 0;
  const result = applyWorkerHandoff(
    checkout,
    target,
    token,
    "dual",
    (exe, args, opts) => {
      calls += 1;
      assert.equal(exe, "python");
      assert.deepEqual(args, [
        join(checkout, "scripts/lenovo_worker/rollout_handoff.py"),
        "schedule",
        "--token",
        token,
        "--sha",
        target,
        "--mode",
        "dual",
      ]);
      assert.equal(opts.cwd, checkout);
      return { status: 0, stdout: JSON.stringify(evidence()) };
    }
  );
  assert.equal(calls, 1);
  assert.equal(result.state, "scheduled");
  assert.equal(
    applyWorkerHandoff(checkout, target, token, "single", () => ({
      status: 2,
      stdout: JSON.stringify(evidence()),
    })).state,
    "partial"
  );
  assert.equal(
    applyWorkerHandoff(checkout, target, token, "single", () => ({
      status: 0,
      stdout: "invalid",
    })).state,
    "refused"
  );
});
