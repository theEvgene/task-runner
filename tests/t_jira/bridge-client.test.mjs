import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { callBridgeHelper } from "../../scripts/t_jira/bridge-client.mjs";

const helper = fileURLToPath(import.meta.url);
const env = { T_JIRA_BRIDGE_HELPER: helper };
const cfg = { dell_python: process.execPath, wait_seconds: 1 };

function request(jobId = "a".repeat(32)) {
  return { action: "fetch", job_id: jobId };
}

test("helper spawn timeout or signal maps to status 3 wait timeout with the original job id", () => {
  for (const result of [
    {
      status: null,
      stdout: "",
      signal: null,
      error: Object.assign(new Error("spawnSync timed out"), {
        code: "ETIMEDOUT",
      }),
    },
    { status: null, stdout: "", signal: "SIGTERM", error: undefined },
  ]) {
    let calls = 0;
    const response = callBridgeHelper({
      cfg,
      request: request(),
      env,
      spawn: () => {
        calls += 1;
        return result;
      },
    });
    assert.equal(calls, 1);
    assert.equal(response.status, 3);
    assert.equal(response.body.ok, false);
    assert.equal(response.body.outcome, "timeout");
    assert.equal(response.body.job_id, "a".repeat(32));
    assert.equal(response.body.error.code, "bridge_wait_timeout");
  }
});

test("helper start failure stays a typed error distinct from a wait timeout", () => {
  assert.throws(
    () =>
      callBridgeHelper({
        cfg,
        request: request(),
        env,
        spawn: () => ({
          status: null,
          stdout: "",
          signal: null,
          error: Object.assign(new Error("not found"), { code: "ENOENT" }),
        }),
      }),
    (error) =>
      error.code === "bridge_python_missing" &&
      error.details?.dell_python === process.execPath
  );
  assert.throws(
    () =>
      callBridgeHelper({
        cfg,
        request: request(),
        env,
        spawn: () => ({
          status: null,
          stdout: "",
          signal: null,
          error: Object.assign(new Error("start failed"), { code: "EACCES" }),
        }),
      }),
    (error) =>
      error.code === "bridge_helper_failed" &&
      error.details?.exit_code === null &&
      error.details?.stage === "start"
  );
});

test("unreadable helper output is an output-stage failure, not a start failure", () => {
  assert.throws(
    () =>
      callBridgeHelper({
        cfg,
        request: request(),
        env,
        spawn: () => ({
          status: 0,
          stdout: "not-json\n",
          signal: null,
          error: undefined,
        }),
      }),
    (error) =>
      error.code === "bridge_helper_failed" &&
      error.details?.exit_code === 0 &&
      error.details?.stage === "output"
  );
});

test("valid helper output is parsed unchanged", () => {
  const body = {
    ok: false,
    outcome: "timeout",
    job_id: "a".repeat(32),
    error: { code: "bridge_wait_timeout", message: "expired" },
  };
  const response = callBridgeHelper({
    cfg,
    request: request(),
    env,
    spawn: () => ({
      status: 3,
      stdout: JSON.stringify(body),
      signal: null,
      error: undefined,
    }),
  });
  assert.equal(response.status, 3);
  assert.deepEqual(response.body, body);
});

test("only the bundled stdlib runner skips Python site startup", () => {
  for (const [environment, flags] of [[{}, ["-I", "-S"]], [env, []]]) {
    callBridgeHelper({
      cfg, request: request(), env: environment,
      spawn: (_, args) => {
        assert.deepEqual(args.slice(0, -1), flags);
        if (environment === env) assert.equal(args.at(-1), helper);
        else assert.match(args.at(-1), /bridge_runner\.py$/);
        return { status: 0, stdout: "{}" };
      },
    });
  }
});
