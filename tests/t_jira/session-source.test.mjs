import assert from "node:assert/strict";
import * as fs from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import {
  discoverWindowsCookie,
  jiraSessionOptions,
  JiraSessionError,
  loadOwnerCookie,
} from "../../scripts/t-jira-session.mjs";
import { effectiveMode, parseTransportFlags } from "../../scripts/t-jira-bridge.mjs";
import { JiraTransport, redactSecrets } from "../../scripts/jira_protocol/protocol.mjs";

const OLD = "JSESSIONID=synthetic-inherited-old";
const FIRST = "JSESSIONID=synthetic-file-one; x=fixture";
const SECOND = "JSESSIONID=synthetic-file-two; x=fixture";

function fixture(t) {
  const dir = fs.mkdtempSync(join(tmpdir(), "jira-session-test-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  // realpath of tmpdir may differ on some hosts; these are owned fixture paths.
  const expected = join(fs.realpathSync(dir), "jira-cookie.txt");
  const discover = () => ({ expected, targets: [join(dir, "wrong.txt"), expected] });
  return { dir, expected, discover };
}

function assertSessionError(run, code) {
  assert.throws(run, (error) => {
    assert.ok(error instanceof JiraSessionError);
    assert.equal(error.code, code);
    assert.equal(typeof error.hint, "string");
    const serialized = JSON.stringify({ ...error, message: error.message });
    for (const secret of [OLD, FIRST, SECOND, "private-error-detail"])
      assert.ok(!serialized.includes(secret));
    return true;
  });
}

test("production reads the verified file per invocation, never inherited cookie", async (t) => {
  const { expected, discover } = fixture(t);
  const env = { JIRA_SESSION_COOKIE: OLD };
  let requests = 0;
  const invoke = async (value) => {
    fs.writeFileSync(expected, `\uFEFF${value}\r\n`);
    const options = jiraSessionOptions({ env, loadCookie: () => loadOwnerCookie({ discover }) });
    const transport = new JiraTransport({ ...options, fetchImpl: async (url, request) => {
      requests += 1;
      assert.equal(url.origin, "https://jira3.tcsbank.ru");
      assert.equal(request.headers.cookie, value);
      assert.equal(request.redirect, "manual");
      return new Response(JSON.stringify({ key: "LEL-9", fields: { parent: null } }));
    } });
    const { payload } = await transport.request({ path: "/rest/api/2/issue/LEL-9", query: { fields: "parent" } });
    assert.deepEqual(redactSecrets(payload), { key: "LEL-9", fields: { parent: null } });
  };
  await invoke(FIRST);
  await invoke(SECOND);
  assert.equal(requests, 2);
  assert.deepEqual(env, { JIRA_SESSION_COOKIE: OLD });
});

test("missing, empty, unreadable, invalid and unverified files fail before constructing transport", (t) => {
  const { expected, discover, dir } = fixture(t);
  const env = { JIRA_SESSION_COOKIE: OLD };
  const run = (options = {}) => jiraSessionOptions({ env, loadCookie: () => loadOwnerCookie({ discover, ...options }) });
  assertSessionError(run, "JIRA_SESSION_MISSING");
  fs.writeFileSync(expected, " \r\n");
  assertSessionError(run, "JIRA_SESSION_EMPTY");
  fs.writeFileSync(expected, FIRST);
  assertSessionError(() => run({ discover: () => ({ expected, targets: [join(dir, "other.txt")] }) }), "JIRA_SESSION_UNVERIFIED");
  assertSessionError(() => run({ discover: () => { throw new Error("private-error-detail"); } }), "JIRA_SESSION_UNVERIFIED");
  assertSessionError(() => run({ io: { ...fs, openSync() { throw Object.assign(new Error("private-error-detail"), { code: "EACCES" }); } } }), "JIRA_SESSION_UNREADABLE");
  for (const bad of ["not-a-header", `${FIRST}\r\nInjected: value`, "JSESSIONID=\0", "JSESSIONID=" + "x".repeat(65536)]) {
    fs.writeFileSync(expected, bad);
    assertSessionError(run, "JIRA_SESSION_INVALID");
  }
  fs.rmSync(expected);
  fs.mkdirSync(expected);
  assertSessionError(run, "JIRA_SESSION_UNVERIFIED");
});

test("a symlink replacing the verified file is refused", { skip: process.platform === "win32" }, (t) => {
  const { expected, dir, discover } = fixture(t);
  const other = join(dir, "other.txt");
  fs.writeFileSync(other, FIRST);
  fs.symlinkSync(other, expected);
  assertSessionError(() => loadOwnerCookie({ discover }), "JIRA_SESSION_UNVERIFIED");
});

test("discovery adapter sends only static shortcut metadata code, not credentials", () => {
  const expected = "C:\\fixture\\private\\jira-cookie.txt";
  const env = { SystemRoot: "C:\\Windows", JIRA_SESSION_COOKIE: OLD, jira_atl_token: "synthetic-token" };
  const result = discoverWindowsCookie({ platform: "win32", env, run(exe, args, opts) {
    assert.match(exe, /WindowsPowerShell\\v1\.0\\powershell\.exe$/);
    assert.deepEqual(args.slice(0, 3), ["-NoProfile", "-NonInteractive", "-Command"]);
    assert.match(args[3], /CreateShortcut/);
    assert.match(args[3], /GetFolderPath\('LocalApplicationData'\)/);
    assert.doesNotMatch(args[3], /Get-Content|Start-Process|\.Save\(/);
    assert.ok(!JSON.stringify({ args, env: opts.env }).includes(OLD));
    assert.ok(!JSON.stringify(opts.env).includes("synthetic-token"));
    return JSON.stringify({ expected, targets: [expected] });
  } });
  assert.deepEqual(result, { expected, targets: [expected] });
  assertSessionError(() => discoverWindowsCookie({ platform: "linux", run() { assert.fail("must not spawn"); } }), "JIRA_SESSION_UNVERIFIED");
  assertSessionError(() => discoverWindowsCookie({ platform: "win32", env, run() { throw new Error("private-error-detail"); } }), "JIRA_SESSION_UNVERIFIED");
});

test("synthetic env fixture credentials require explicit loopback, and do not read owner file", () => {
  const loadCookie = () => assert.fail("must not discover production cookie");
  for (const origin of ["http://127.0.0.1:1", "http://localhost:1", "http://[::1]:1"]) {
    const options = jiraSessionOptions({ env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_SESSION_COOKIE: OLD }, loadCookie });
    assert.equal(options.cookie, OLD);
    assert.equal(new JiraTransport(options).origin, origin);
  }
  for (const origin of [undefined, "https://jira3.tcsbank.ru", "https://example.invalid", "file:///tmp/test"]) {
    assertSessionError(() => jiraSessionOptions({ env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: origin, JIRA_SESSION_COOKIE: OLD }, loadCookie }), "JIRA_SESSION_TEST_ORIGIN");
  }
  const options = jiraSessionOptions({ env: { JIRA_BASE_URL: "https://example.invalid", JIRA_SESSION_COOKIE: OLD }, loadCookie: () => FIRST });
  assert.throws(() => new JiraTransport(options), /Jira origin must be/);
});

test("401 remains a single terminal read denial with no credential in error", async () => {
  let calls = 0;
  const transport = new JiraTransport({ ...jiraSessionOptions({ env: {}, loadCookie: () => FIRST }), fetchImpl: async () => {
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
