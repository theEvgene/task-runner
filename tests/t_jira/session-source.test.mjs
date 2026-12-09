import assert from "node:assert/strict";
import { test } from "node:test";
import { jiraTransportOptions, JiraSessionError } from "../../scripts/t-jira-session.mjs";
import { effectiveMode, parseTransportFlags } from "../../scripts/t-jira-bridge.mjs";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";

const SECRET = "synthetic-secret-token-value";

function assertSessionError(run, code) {
  assert.throws(run, error => {
    assert.ok(error instanceof JiraSessionError);
    assert.equal(error.code, code);
    assert.equal(typeof error.hint, "string");
    assert.ok(!JSON.stringify(error).includes(SECRET));
    return true;
  });
}

function fakeDp(token = SECRET) {
  const calls = [];
  return {
    calls,
    resolveExecutable: () => "trusted-dp.exe",
    run: async (exe, argv, options) => {
      calls.push({ exe, argv, options });
      return Buffer.from(token);
    },
  };
}

test("production options pin jira3 and obtain only a DevPlatform token", async () => {
  const dp = fakeDp();
  const options = jiraTransportOptions({ env: { USERPROFILE: "fixture" }, ...dp });
  assert.equal(options.origin, "https://jira3.tcsbank.ru");
  assert.equal(typeof options.tokenProvider, "function");
  assert.equal(options.cookie, undefined);
  assert.equal(options.atlToken, undefined);
  assert.equal(await options.tokenProvider(), SECRET);
  assert.deepEqual(dp.calls[0].argv, ["auth", "print-token"]);
  assert.equal(dp.calls[0].options.env.USERPROFILE, "fixture");
  assert.equal(dp.calls[0].options.env.JIRA_SESSION_COOKIE, undefined);
  assert.equal(JSON.stringify(options).includes(SECRET), false);
});

test("production refuses any other Jira origin and never reads inherited cookies", () => {
  assertSessionError(
    () => jiraTransportOptions({ env: { JIRA_BASE_URL: "https://example.invalid", ...fakeDp() } }),
    "JIRA_SESSION_ORIGIN"
  );
  const options = jiraTransportOptions({
    env: { JIRA_SESSION_COOKIE: "JSESSIONID=synthetic", JIRA_TOKEN: "inherited" },
    ...fakeDp(),
  });
  assert.equal(options.origin, "https://jira3.tcsbank.ru");
  assert.equal("cookie" in options, false);
  assert.equal("token" in options, false);
});

test("loopback fixture mode requires an explicit synthetic token", () => {
  for (const origin of ["http://127.0.0.1:1", "http://localhost:1", "http://[::1]:1"]) {
    const options = jiraTransportOptions({
      env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_TEST_TOKEN: "fixture-token" },
    });
    assert.equal(options.token, "fixture-token");
    assert.equal(options.allowTestOrigin, true);
    assert.equal(new JiraTransport(options).origin, origin);
  }
  for (const origin of [undefined, "https://jira3.tcsbank.ru", "https://example.invalid", "file:///tmp/test"]) {
    assertSessionError(
      () => jiraTransportOptions({
        env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_TEST_TOKEN: "fixture-token" },
      }),
      "JIRA_SESSION_TEST_ORIGIN"
    );
  }
  assertSessionError(
    () => jiraTransportOptions({
      env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: "http://127.0.0.1:1" },
    }),
    "JIRA_TEST_TOKEN_MISSING"
  );
  assertSessionError(
    () => jiraTransportOptions({
      env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: "http://127.0.0.1:1", JIRA_TEST_TOKEN: "bad token" },
    }),
    "JIRA_TEST_TOKEN_INVALID"
  );
});

test("401 remains a single terminal read denial with no token in error", async () => {
  let calls = 0;
  const transport = new JiraTransport({
    ...jiraTransportOptions({
      env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: "http://127.0.0.1:9123", JIRA_TEST_TOKEN: "fixture-token" },
    }),
    fetchImpl: async (_url, options) => {
      calls += 1;
      assert.equal(options.headers.authorization, "Bearer fixture-token");
      return new Response(JSON.stringify({ errorMessages: ["unauthorized"] }), { status: 401 });
    },
  });
  await assert.rejects(transport.request({ path: "/rest/api/2/issue/LEL-9" }), (error) => {
    assert.equal(error.status, 401);
    assert.equal(error.message, "Jira returned HTTP 401");
    assert.ok(!JSON.stringify(error).includes("fixture-token"));
    return true;
  });
  assert.equal(calls, 1);
});

test("routing does not use credential presence; signed explicit local wins", () => {
  assert.equal(effectiveMode("auto", { JIRA_TEST_TOKEN: SECRET }), "bridge");
  assert.equal(effectiveMode("auto", {}), "bridge");
  assert.equal(effectiveMode("auto", { T_JIRA_LOCAL: "1" }), "lenovo-local");
  assert.equal(effectiveMode("auto", { JIRA_PROTOCOL_TEST_MODE: "1" }), "lenovo-local");
  assert.equal(effectiveMode("bridge", { T_JIRA_LOCAL: "1", JIRA_TEST_TOKEN: SECRET }), "bridge");
  const parsed = parseTransportFlags(["read-fields", "--issue", "LEL-9", "--fields", "parent", "--mode", "lenovo-local"]);
  assert.equal(effectiveMode(parsed.mode, {}), "lenovo-local");
});
