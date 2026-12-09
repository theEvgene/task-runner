import assert from "node:assert/strict";
import { test } from "node:test";
import { SpiritReadExecutor, runBounded, spiritEnvironment } from "../../scripts/jira_protocol/spirit-read.mjs";
import { jiraSessionOptions } from "../../scripts/t-jira-session.mjs";
import { createJiraExecutor } from "../../scripts/t-jira-executor.mjs";

const fakeExe = "trusted-dp.exe";
const issue = { key: "LEL-9", fields: { summary: "Привет", assignee: null, privateField: "not requested" } };
const page = { startAt: 0, total: 1, maxResults: 1, issues: [issue] };

function executor(values, calls = [], env = {}) {
  return new SpiritReadExecutor({ env, resolveExecutable: () => fakeExe, run: async (exe, argv, options) => {
    calls.push({ exe, argv, options });
    return Buffer.from(values.shift());
  } });
}

const errorCode = code => err => err.code === code && !err.message.includes("fixture-secret");

test("explicit instance, operation arguments, UTF-8/BOM and stripped credentials", async () => {
  const calls = [];
  const dp = executor(["\uFEFF" + JSON.stringify(issue), JSON.stringify(page)], calls, { Jira_Token: "fixture-secret", JIRA_SESSION_COOKIE: "old", T_JIRA_LEGACY_SESSION_COOKIE: "legacy", DP_NO_WARNINGS: "false", USERPROFILE: "fixture-profile" });
  assert.deepEqual(await dp.readIssue("LEL-9"), issue);
  assert.deepEqual(await dp.searchPage({ jql: 'text ~ "Привет"', startAt: 0, maxResults: 1, fields: ["summary", "status"] }), page);
  assert.deepEqual(calls[0].argv, ["jira", "issue", "--jira-instance", "jira3", "--key", "LEL-9", "--raw"]);
  assert.deepEqual(calls[1].argv, ["jira", "jql_search", "--jira-instance", "jira3", "--jql", 'text ~ "Привет"', "--start-at", "0", "--max-results", "1", "--only-fields", "key,summary,status"]);
  assert.deepEqual(calls[0].options.env, { USERPROFILE: "fixture-profile", DP_NO_WARNINGS: "true" });
  assert.ok(calls.every(call => call.exe === fakeExe));
});

test("invalid JSON, warnings, mismatched key and malformed fields fail closed", async () => {
  for (const payload of ["warning\n{}", "{} {}", JSON.stringify({ ...issue, key: "LEL-8" }), JSON.stringify({ ...issue, fields: [] })]) {
    await assert.rejects(executor([payload]).readIssue("LEL-9"), errorCode("JIRA_SPIRIT_FORMAT"));
  }
  await assert.rejects(executor(["{}"]).searchPage({ jql: "x", startAt: 0, maxResults: 1, fields: [] }), errorCode("JIRA_SPIRIT_FORMAT"));
});

test("selection never falls back from Spirit; loopback fixture and legacy are explicit", () => {
  const options = { resolveExecutable: () => fakeExe, run: async () => Buffer.from("{}") };
  const legacy = () => "legacy";
  assert.ok(createJiraExecutor(() => assert.fail("fallback"), { env: {}, ...options }) instanceof SpiritReadExecutor);
  assert.equal(createJiraExecutor(legacy, { env: { T_JIRA_READ_EXECUTOR: "legacy" }, ...options }), "legacy");
  assert.equal(createJiraExecutor(legacy, { env: { JIRA_PROTOCOL_TEST_MODE: "1" }, ...options }), "legacy");
  assert.throws(() => createJiraExecutor(legacy, { env: { T_JIRA_READ_EXECUTOR: "unexpected" }, ...options }), errorCode("JIRA_EXECUTOR_CONFIG"));
  assert.throws(() => createJiraExecutor(() => assert.fail("fallback"), { env: {}, resolveExecutable() { throw new Error("unavailable"); } }), /unavailable/);
  assert.throws(() => createJiraExecutor(legacy, { env: { JIRA_BASE_URL: "https://other.invalid" }, ...options }), errorCode("JIRA_SPIRIT_INSTANCE"));
});

test("real subprocess preserves argv as data and closes stdin", async () => {
  const raw = await runBounded(process.execPath, ["-e", "process.stdin.resume(); process.stdin.on('end',()=>process.stdout.write(process.argv[1]))", "тест; $(echo nope)"], { env: spiritEnvironment(process.env) });
  assert.equal(raw.toString("utf8"), "тест; $(echo nope)");
});

test("real subprocess auth and permission failures have safe diagnostics", async () => {
  for (const [status, code] of [[401, "JIRA_SPIRIT_AUTH"], [403, "JIRA_SPIRIT_FORBIDDEN"], [404, "JIRA_SPIRIT_NOT_FOUND"]]) {
    await assert.rejects(runBounded(process.execPath, ["-e", "console.error('HTTP " + status + " fixture-secret'); process.exit(1)"]), errorCode(code));
  }
});

test("real subprocess output and time limits apply to both streams", async () => {
  for (const stream of ["stdout", "stderr"]) {
    await assert.rejects(runBounded(process.execPath, ["-e", "process." + stream + ".write('x'.repeat(4096))"], { maxBuffer: 128 }), errorCode("JIRA_SPIRIT_OUTPUT_LIMIT"));
  }
  await assert.rejects(runBounded(process.execPath, ["-e", "setTimeout(()=>{}, 10000)"], { timeout: 50 }), errorCode("JIRA_SPIRIT_TIMEOUT"));
  await assert.rejects(runBounded("missing-dp-fixture-123456", []), errorCode("JIRA_SPIRIT_SPAWN"));
});

test("legacy session is separate from fixture cookie and never requires a file", () => {
  assert.throws(() => jiraSessionOptions({ env: { JIRA_SESSION_COOKIE: "session=fixture-secret" } }), errorCode("JIRA_SESSION_MISSING"));
  assert.equal(jiraSessionOptions({ env: { T_JIRA_LEGACY_SESSION_COOKIE: "session=legacy" } }).cookie, "session=legacy");
  assert.throws(() => jiraSessionOptions({ env: { T_JIRA_LEGACY_SESSION_COOKIE: "bad\nfixture-secret" } }), errorCode("JIRA_SESSION_INVALID"));
  assert.throws(() => jiraSessionOptions({ env: { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: "https://jira3.tcsbank.ru" } }), errorCode("JIRA_SESSION_TEST_ORIGIN"));
});
