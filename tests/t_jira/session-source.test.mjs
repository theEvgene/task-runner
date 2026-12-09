import assert from "node:assert/strict";
import { test } from "node:test";
import { jiraSessionOptions, JiraSessionError } from "../../scripts/t-jira-session.mjs";
import { effectiveMode, parseTransportFlags } from "../../scripts/t-jira-bridge.mjs";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";

const OLD = "JSESSIONID=synthetic-inherited-old";
const FIRST = "JSESSIONID=synthetic-legacy; x=fixture";

function assertSessionError(run, code) {
  assert.throws(run, error => {
    assert.ok(error instanceof JiraSessionError);
    assert.equal(error.code, code);
    assert.equal(typeof error.hint, "string");
    assert.ok(!JSON.stringify(error).includes(OLD));
    assert.ok(!JSON.stringify(error).includes(FIRST));
    return true;
  });
}

test("unmigrated operations use only explicitly provisioned Lenovo legacy session", () => {
  assertSessionError(() => jiraSessionOptions({ env: { JIRA_SESSION_COOKIE: OLD } }), "JIRA_SESSION_MISSING");
  const env = { JIRA_SESSION_COOKIE: OLD, T_JIRA_LEGACY_SESSION_COOKIE: FIRST, T_JIRA_LEGACY_ATL_TOKEN: "synthetic-atl" };
  assert.equal(jiraSessionOptions({ env }).cookie, FIRST);
  assert.equal(jiraSessionOptions({ env }).atlToken, "synthetic-atl");
  assertSessionError(() => jiraSessionOptions({ env: { T_JIRA_LEGACY_SESSION_COOKIE: "invalid" } }), "JIRA_SESSION_INVALID");
});

test("synthetic env fixture credentials require explicit loopback", () => {
  for (const origin of ["http://127.0.0.1:1", "http://localhost:1", "http://[::1]:1"]) {
    const options = jiraSessionOptions({ env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_SESSION_COOKIE: OLD } });
    assert.equal(options.cookie, OLD);
    assert.equal(new JiraTransport(options).origin, origin);
  }
  for (const origin of [undefined, "https://jira3.tcsbank.ru", "https://example.invalid", "file:///tmp/test"]) {
    assertSessionError(() => jiraSessionOptions({ env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_SESSION_COOKIE: OLD } }), "JIRA_SESSION_TEST_ORIGIN");
  }
  const options = jiraSessionOptions({ env: { JIRA_BASE_URL: "https://example.invalid", T_JIRA_LEGACY_SESSION_COOKIE: FIRST } });
  assert.throws(() => new JiraTransport(options), /Jira origin must be/);
});

test("401 remains a single terminal read denial with no credential in error", async () => {
  let calls = 0;
  const transport = new JiraTransport({ ...jiraSessionOptions({ env: { T_JIRA_LEGACY_SESSION_COOKIE: FIRST } }), fetchImpl: async () => {
    calls += 1;
    return new Response(JSON.stringify({ errorMessages: ["unauthorized"] }), { status: 401 });
  } });
  await assert.rejects(transport.request({ path: "/rest/api/2/issue/LEL-9" }), (error) => {
    assert.equal(error.status, 401);
    assert.equal(error.message, "Jira returned HTTP 401");
    assert.ok(!JSON.stringify(error).includes(FIRST));
    return true;
  });
  assert.equal(calls, 1);
});

test("routing does not use credential presence; signed explicit local wins", () => {
  assert.equal(effectiveMode("auto", { JIRA_SESSION_COOKIE: OLD }), "bridge");
  assert.equal(effectiveMode("auto", {}), "bridge");
  assert.equal(effectiveMode("auto", { T_JIRA_LOCAL: "1" }), "lenovo-local");
  assert.equal(effectiveMode("auto", { JIRA_PROTOCOL_TEST_MODE: "1" }), "lenovo-local");
  assert.equal(effectiveMode("bridge", { T_JIRA_LOCAL: "1", JIRA_SESSION_COOKIE: OLD }), "bridge");
  const parsed = parseTransportFlags(["read-fields", "--issue", "LEL-9", "--fields", "parent", "--mode", "lenovo-local"]);
  assert.equal(effectiveMode(parsed.mode, {}), "lenovo-local");
});
