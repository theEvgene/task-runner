import assert from "node:assert/strict";
import { test } from "node:test";
import {
  createJiraExecutor,
  selectedJiraExecutor,
  assertSpiritCapability,
  bindExecutorPlan,
  assertPlanExecutor,
} from "../../scripts/t-jira-executor.mjs";
import { SpiritOperationExecutor } from "../../scripts/jira_protocol/spirit-operations.mjs";
import { JiraAmbiguousOutcome } from "../../scripts/jira_protocol/protocol.mjs";
import { JiraSessionError } from "../../scripts/t-jira-session.mjs";

const meta = { projects: [{ key: "LEL", id: "10848", issuetypes: [
  { id: "100", name: "Task", subtask: false },
  { id: "101", name: "Sub-task", subtask: true, fields: {
    summary: { required: true }, description: { required: false },
    customfield_10001: { required: false },
  } },
] }] };
const metadataRequest = { path: "/rest/api/2/issue/createmeta", query: {
  projectKeys: "LEL", expand: "projects.issuetypes.fields",
} };
const createRequest = { method: "POST", path: "/rest/api/2/issue", mutation: true, json: { fields: {
  project: { id: "10848" }, parent: { key: "LEL-1" }, issuetype: { id: "101" },
  summary: 'Создать "тест"', description: "первая\nвторая",
  customfield_10001: { id: "5", value: "Опция" },
} } };
const hasCode = code => error => error.code === code;

function fixture(values, env = {}) {
  const calls = [];
  const executor = createJiraExecutor(() => assert.fail("legacy factory called"), {
    env, resolveExecutable: () => "trusted-dp.exe",
    run: async (exe, argv, options) => {
      calls.push({ exe, argv, env: options.env });
      assert.ok(values.length, "Unexpected Spirit call");
      const next = values.shift();
      if (next instanceof Error) throw next;
      return Buffer.from(typeof next === "string" ? next : JSON.stringify(next));
    },
  });
  return { executor, calls };
}

test("unified executor ignores credential presence and does not fall back", () => {
  const env = { JIRA_TOKEN: "old", T_JIRA_LEGACY_SESSION_COOKIE: "synthetic" };
  assert.equal(selectedJiraExecutor(env), "spirit");
  assert.ok(fixture([], env).executor instanceof SpiritOperationExecutor);
  assert.equal(createJiraExecutor(() => "legacy", { env: { T_JIRA_EXECUTOR: "legacy" } }), "legacy");
  assert.equal(selectedJiraExecutor({ T_JIRA_READ_EXECUTOR: "legacy" }), "legacy");
  assert.equal(selectedJiraExecutor({ JIRA_PROTOCOL_TEST_MODE: "1" }), "fixture");
  assert.throws(() => selectedJiraExecutor({ T_JIRA_EXECUTOR: "spirit", T_JIRA_READ_EXECUTOR: "legacy" }), hasCode("JIRA_EXECUTOR_CONFIG"));
  assert.throws(() => createJiraExecutor(() => assert.fail("fallback"), {
    env: {}, resolveExecutable() { throw new Error("unavailable"); },
  }), /unavailable/);
});

test("subtask metadata, native create and raw readback use the same profile and instance", async () => {
  const issue = { key: "LEL-2", fields: { summary: createRequest.json.fields.summary } };
  const { executor, calls } = fixture([meta, { key: "LEL-2" }, issue], {
    USERPROFILE: "fixture", Jira_Token: "secret", T_JIRA_LEGACY_SESSION_COOKIE: "secret",
    T_JIRA_LEGACY_ATL_TOKEN: "secret", JIRA_SESSION_COOKIE: "secret",
  });
  assert.deepEqual((await executor.request(metadataRequest)).payload, meta);
  assert.deepEqual((await executor.request(createRequest)).payload, { key: "LEL-2" });
  assert.deepEqual((await executor.request({ path: "/rest/api/2/issue/LEL-2" })).payload, issue);
  assert.deepEqual(calls.map(call => call.argv), [
    ["jira", "create", "--jira-instance", "jira3", "--project-key", "LEL", "--show-meta", "--output", "json"],
    ["jira", "create", "--jira-instance", "jira3", "--project-key", "LEL", "--issue-type", "Sub-task",
      "--summary", 'Создать "тест"', "--parent", "LEL-1", "--output", "json",
      "--field", 'customfield_10001={"id":"5","value":"Опция"}',
      "--field", 'description="первая\\nвторая"'],
    ["jira", "issue", "--jira-instance", "jira3", "--key", "LEL-2", "--raw"],
  ]);
  assert.ok(calls.every(call => call.exe === "trusted-dp.exe"));
  assert.ok(calls.every(call => !JSON.stringify(call.env).includes("secret")));
  assert.ok(calls.every(call => call.env.DP_NO_WARNINGS === "true" && call.env.USERPROFILE === "fixture"));
});

test("incomplete or ambiguous live create metadata cannot lead to a guessed write", async () => {
  for (const value of [
    { fields: [] },
    { projects: [{ ...meta.projects[0], issuetypes: [{ ...meta.projects[0].issuetypes[1], fields: {} }] }] },
    { projects: [{ ...meta.projects[0], issuetypes: [...meta.projects[0].issuetypes, { ...meta.projects[0].issuetypes[1], id: "102" }] }] },
  ]) {
    const { executor, calls } = fixture([value]);
    await assert.rejects(executor.request(metadataRequest), hasCode("JIRA_SPIRIT_CAPABILITY_UNAVAILABLE"));
    await assert.rejects(executor.request(createRequest), hasCode("JIRA_SPIRIT_CAPABILITY_UNAVAILABLE"));
    assert.equal(calls.length, 1);
  }
});

test("oversized or unmodeled create input fails without spawning a write", async () => {
  const { executor, calls } = fixture([meta]);
  await executor.request(metadataRequest);
  for (const fields of [
    { ...createRequest.json.fields, summary: "-unexpected-option" },
    { ...createRequest.json.fields, description: "x".repeat(30000) },
    { ...createRequest.json.fields, customfield_99999: "unmodeled" },
  ]) {
    await assert.rejects(executor.request({ ...createRequest, json: { fields } }), hasCode("JIRA_SPIRIT_INPUT_UNSUPPORTED"));
  }
  assert.equal(calls.length, 1);
});

test("partial create result, malformed output or denied write is unknown and never retried", async () => {
  for (const result of [
    { success: true }, "warning\n{}", new Error("plugin exit 2"),
    new JiraSessionError("JIRA_SPIRIT_FORBIDDEN", "denied", "restore profile", 403),
  ]) {
    const { executor, calls } = fixture([meta, result]);
    await executor.request(metadataRequest);
    await assert.rejects(executor.request(createRequest), JiraAmbiguousOutcome);
    assert.equal(calls.length, 2);
  }
});

test("assignment and workflow use native commands, with explicit form-free evidence", async () => {
  const { executor, calls } = fixture([
    { issueKey: "LEL-1", total: 3, transitions: [
      { id: 11, name: "Go", targetStatus: "22", hasTransitionView: false },
      { id: 12, name: "Unknown form", targetStatus: "33" },
      { id: 13, name: "Required field", targetStatus: "44", hasTransitionView: false, fields: { x: { required: true } } },
    ] }, { key: "LEL-1" }, { key: "LEL-1" },
  ]);
  const { payload } = await executor.request({ action: "available-transitions", key: "LEL-1" });
  assert.deepEqual(payload.transitions.map(t => [t.id, t.targetStatus, t.hasTransitionView]),
    [[11, "22", false], [12, "33", true], [13, "44", true]]);
  await executor.request({ action: "assign", method: "POST", key: "LEL-1", login: "reviewer", mutation: true });
  await executor.request({ method: "POST", path: "/rest/api/2/issue/LEL-1/transitions", json: { transition: { id: "11" } }, mutation: true });
  assert.deepEqual(calls.map(c => c.argv), [
    ["jira", "workflow", "available", "--jira-instance", "jira3", "--key", "LEL-1", "--output", "json"],
    ["jira", "update", "--jira-instance", "jira3", "--key", "LEL-1", "--assignee", "reviewer", "--output", "json"],
    ["jira", "workflow", "move", "--jira-instance", "jira3", "--key", "LEL-1", "--id", "11", "--output", "json"],
  ]);
});

test("comment collection requires proof of completeness, and text write is not a fabricated JSON id", async () => {
  const raw = { key: "LEL-1", fields: { comment: { startAt: 0, total: 2, comments: [
    { id: "1", body: "old" }, { id: "2", body: "new" },
  ] } } };
  const partial = { key: "LEL-1", fields: { comment: { ...raw.fields.comment, total: 3 } } };
  const { executor, calls } = fixture([raw, partial, "Comment added"]);
  const path = "/rest/api/2/issue/LEL-1/comment";
  assert.deepEqual((await executor.request({ path, query: { startAt: 1, maxResults: 1 } })).payload,
    { startAt: 1, maxResults: 1, total: 2, comments: [{ id: "2", body: "new" }] });
  await assert.rejects(executor.request({ path }), hasCode("JIRA_SPIRIT_COMMENTS_INCOMPLETE"));
  const body = '{{anchor:agent-comment-fixture}}Привет\n"world"';
  assert.equal((await executor.request({ method: "POST", path, mutation: true, json: { body } })).payload, null);
  assert.deepEqual(calls.at(-1).argv, ["jira", "comment", "--jira-instance", "jira3", "--key", "LEL-1", "--text", body]);
});

test("unsupported capabilities refuse before any plugin write or fallback", async () => {
  const { executor, calls } = fixture([]);
  for (const [command, args] of [
    ["flag", {}], ["create-backlog-issue", {}], ["transition", {}],
    ["transition-to-status", { status: "Done" }],
  ]) assert.throws(() => assertSpiritCapability(command, args, "spirit"), hasCode("JIRA_SPIRIT_CAPABILITY_UNAVAILABLE"));
  assert.doesNotThrow(() => assertSpiritCapability("transition-to-status", { status: "22" }, "spirit"));
  await assert.rejects(executor.request({ method: "PUT", path: "/rest/greenhopper/1.0/xboard/transitionAndRank", mutation: true }), hasCode("JIRA_SPIRIT_CAPABILITY_UNAVAILABLE"));
  assert.equal(calls.length, 0);
});

test("new confirmation binds op id, instance and executor; historical plan cannot switch silently", () => {
  const original = { kind: "subtask", confirmation: "digest" };
  const bound = bindExecutorPlan("op1", original, "spirit");
  assert.equal(bound.operationConfirmation, "digest");
  assert.notEqual(bound.confirmation, original.confirmation);
  assert.notEqual(bound.confirmation, bindExecutorPlan("op2", original, "spirit").confirmation);
  assert.equal(bound.executor, "spirit");
  assert.doesNotThrow(() => assertPlanExecutor(bound, "spirit"));
  assert.throws(() => assertPlanExecutor(bound, "legacy"), hasCode("JIRA_EXECUTOR_MISMATCH"));
  assert.throws(() => assertPlanExecutor(original, "spirit"), hasCode("JIRA_EXECUTOR_MISMATCH"));
  assert.doesNotThrow(() => assertPlanExecutor(original, "legacy"));
  assert.doesNotThrow(() => assertPlanExecutor(original, "fixture"));
});
