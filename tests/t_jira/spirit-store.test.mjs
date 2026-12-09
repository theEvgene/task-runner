import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { operationStore } from "../../scripts/t-jira-store.mjs";
import { createJiraExecutor } from "../../scripts/t-jira-executor.mjs";
import { JiraSessionError } from "../../scripts/t-jira-session.mjs";
import { parseBatchFile } from "../../scripts/jira_protocol/batch-parse.mjs";

const project = { key: "LEL", id: "10848" };
const task = { id: "100", name: "Task", subtask: false };
const subtask = { id: "101", name: "Sub-task", subtask: true };
const meta = { projects: [{ ...project, issuetypes: [task, {
  ...subtask, fields: { summary: { name: "Summary", required: true }, description: { name: "Description", required: false } },
}] }] };
const buffer = value => Buffer.from(JSON.stringify(value));

async function setup(t) {
  const root = await mkdtemp(join(tmpdir(), "spirit-store-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const issues = new Map([["LEL-1", { key: "LEL-1", id: "1", fields: {
    project, issuetype: task, summary: "Parent", subtasks: [],
    status: { id: "10", name: "Open" }, assignee: null,
    comment: { startAt: 0, total: 0, comments: [] },
  } }]]);
  const events = [];
  const state = { executor: "spirit", failCreatedRead: false, denyCreate: false, loseCommentAck: false };
  const run = async (_exe, argv, options) => {
    assert.equal(options.env.DP_NO_WARNINGS, "true");
    assert.ok(!options.env.T_JIRA_LEGACY_SESSION_COOKIE && !options.env.JIRA_TOKEN);
    assert.equal(argv[0], "jira");
    const param = name => argv[argv.indexOf(name) + 1];
    assert.equal(param("--jira-instance"), "jira3");
    events.push(argv);
    if (argv[1] === "create" && argv.includes("--show-meta")) return buffer(meta);
    if (argv[1] === "create") {
      if (state.denyCreate) throw new JiraSessionError("JIRA_SPIRIT_FORBIDDEN", "denied", "restore profile", 403);
      const key = `LEL-${issues.size + 1}`;
      const fields = { project, issuetype: subtask, parent: { key: param("--parent"), id: "1" }, summary: param("--summary") };
      argv.forEach((value, i) => {
        if (value !== "--field") return;
        const field = argv[i + 1];
        const at = field.indexOf("=");
        fields[field.slice(0, at)] = JSON.parse(field.slice(at + 1));
      });
      issues.set(key, { key, id: String(issues.size + 1), fields });
      issues.get("LEL-1").fields.subtasks.push({ key, fields: { summary: fields.summary } });
      return buffer({ key });
    }
    const key = param("--key");
    const issue = issues.get(key);
    assert.ok(issue, `Unexpected issue ${key}`);
    if (argv[1] === "issue") {
      if (key !== "LEL-1" && state.failCreatedRead) {
        state.failCreatedRead = false;
        throw new JiraSessionError("JIRA_SPIRIT_TIMEOUT", "read interrupted");
      }
      return buffer(issue);
    }
    if (argv[1] === "update") {
      issue.fields.assignee = { name: param("--assignee") };
      return buffer({ key });
    }
    if (argv[1] === "workflow" && argv[2] === "available")
      return buffer({ issueKey: key, total: 1, transitions: [
        { id: 11, name: "Finish", targetStatus: "20", hasTransitionView: false },
      ] });
    if (argv[1] === "workflow" && argv[2] === "move") {
      assert.equal(param("--id"), "11");
      issue.fields.status = { id: "20", name: "Done" };
      return buffer({ key });
    }
    if (argv[1] === "comment") {
      issue.fields.comment.comments.push({ id: "51", body: param("--text") });
      issue.fields.comment.total++;
      if (state.loseCommentAck) throw new JiraSessionError("JIRA_SPIRIT_TIMEOUT", "ack lost");
      return Buffer.from("Comment added");
    }
    assert.fail(`Unexpected Spirit command ${argv[1]}`);
  };
  const factory = () => createJiraExecutor(() => assert.fail("legacy factory called"), {
    env: { T_JIRA_EXECUTOR: state.executor }, resolveExecutable: () => "trusted-dp.exe", run,
  });
  const store = operationStore(root, { executor: () => state.executor });
  const writes = () => events.filter(argv => (argv[1] === "create" && !argv.includes("--show-meta"))
    || ["update", "comment"].includes(argv[1]) || (argv[1] === "workflow" && argv[2] === "move"));
  return { root, state, store, factory, events, writes, issues };
}

test("single subtask plan, confirmed write and cached confirm use Spirit without a cookie", async t => {
  const { root, state, store, factory, writes } = await setup(t);
  const plan = await store.planSubtask("one", factory(), { parent: "LEL-1", summary: "Сделать", description: "a\nb" });
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(plan.executor, "spirit");
  const persisted = JSON.parse(await readFile(join(root, "one.plan.json"), "utf8"));
  assert.equal(persisted.executor, "spirit");
  assert.notEqual(persisted.operationConfirmation, plan.confirmation);
  assert.equal(writes().length, 0);
  state.executor = "legacy";
  await assert.rejects(store.confirm("one", plan.confirmation, () => assert.fail("executor switched")), e => e.code === "JIRA_EXECUTOR_MISMATCH");
  state.executor = "spirit";
  const result = await store.confirm("one", plan.confirmation, factory);
  assert.equal(result.state, "Completed");
  assert.equal(result.issue.key, "LEL-2");
  assert.equal(result.confirmation, plan.confirmation);
  assert.equal(writes().length, 1);
  state.executor = "legacy";
  assert.deepEqual(await store.confirm("one", plan.confirmation, () => assert.fail("cached confirm initialized transport")), result);
  assert.equal(writes().length, 1);
});

test("oversized inputs and unproven parent identity are refused during planning", async t => {
  const { store, factory, writes, issues } = await setup(t);
  const input = { parent: "LEL-1", summary: "x".repeat(30000) };
  await assert.rejects(store.planSubtask("too-long", factory(), input),
    e => e.code === "JIRA_SPIRIT_INPUT_UNSUPPORTED");
  await assert.rejects(store.planBatch("long-batch", factory(), {
    parent: "LEL-1", items: parseBatchFile(JSON.stringify([{ summary: input.summary }]))
  }), e => e.code === "JIRA_SPIRIT_INPUT_UNSUPPORTED");
  issues.get("LEL-1").fields.issuetype = { id: "999", subtask: true };
  await assert.rejects(store.planSubtask("bad-parent", factory(), {
    parent: "LEL-1", summary: "child",
  }), /non-subtask/);
  assert.equal(writes().length, 0);
});

test("known created key survives failed readback; resume verifies it with no second create", async t => {
  const { state, store, factory, writes } = await setup(t);
  const plan = await store.planSubtask("recover", factory(), { parent: "LEL-1", summary: "Recover" });
  state.failCreatedRead = true;
  const uncertain = await store.confirm("recover", plan.confirmation, factory);
  assert.equal(uncertain.state, "Unknown");
  assert.equal(uncertain.observation.issueKey, "LEL-2");
  assert.equal(writes().length, 1);
  state.executor = "legacy";
  await assert.rejects(store.resume("recover", () => assert.fail("executor switched")), e => e.code === "JIRA_EXECUTOR_MISMATCH");
  state.executor = "spirit";
  const recovered = await store.resume("recover", factory);
  assert.equal(recovered.state, "Completed");
  assert.equal(recovered.issue.key, "LEL-2");
  assert.equal(writes().length, 1);
});

test("batch creates each confirmed item once and stops on a denied Spirit mutation", async t => {
  const good = await setup(t);
  const args = { parent: "LEL-1", items: parseBatchFile('[{"summary":"First"},{"summary":"Second"}]') };
  const plan = await good.store.planBatch("batch", good.factory(), args);
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(good.writes().length, 0);
  const result = await good.store.confirm("batch", plan.confirmation, good.factory);
  assert.equal(result.state, "Completed");
  assert.equal(good.writes().length, 2);
  assert.equal(new Set(result.results.map(item => item.key)).size, 2);
  await good.store.confirm("batch", plan.confirmation, () => assert.fail("cached confirm initialized transport"));
  assert.equal(good.writes().length, 2);

  const denied = await setup(t);
  const other = await denied.store.planBatch("denied", denied.factory(), args);
  denied.state.denyCreate = true;
  const unknown = await denied.store.confirm("denied", other.confirmation, denied.factory);
  assert.equal(unknown.state, "Unknown");
  assert.equal(denied.writes().length, 1);
  await denied.store.resume("denied", denied.factory);
  assert.equal(denied.writes().length, 1);
});

test("assign and numeric status route retain plan and readback without ATL or cookie", async t => {
  const { store, factory, writes } = await setup(t);
  const assign = await store.planWrite("assign", factory(), "assign", { issueKey: "LEL-1", assignee: "reviewer" });
  const assigned = await store.confirm("assign", assign.confirmation, factory);
  assert.equal(assigned.state, "Completed");
  assert.equal(assigned.readback.assignee, "reviewer");
  const move = await store.planTarget("move", factory(), { issueKey: "LEL-1", status: "20" });
  const moved = await store.confirm("move", move.confirmation, factory);
  assert.equal(moved.state, "Completed");
  assert.equal(moved.readback.statusId, "20");
  assert.equal(writes().length, 2);
});

test("comment requires exact readback; lost acknowledgement stays unknown with one write", async t => {
  const good = await setup(t);
  const args = { issueKey: "LEL-1", fragments: [{ type: "text", text: "Привет" }] };
  const plan = await good.store.planComment("comment", args);
  assert.equal(good.events.length, 0);
  const confirmed = await good.store.confirm("comment", plan.confirmation, good.factory);
  assert.equal(confirmed.state, "Completed");
  assert.equal(confirmed.commentId, "51");
  assert.equal(good.writes().length, 1);
  const lost = await setup(t);
  const other = await lost.store.planComment("lost", args);
  lost.state.loseCommentAck = true;
  assert.equal((await lost.store.confirm("lost", other.confirmation, lost.factory)).state, "Unknown");
  assert.equal((await lost.store.resume("lost", lost.factory)).state, "Unknown");
  await lost.store.confirm("lost", other.confirmation, () => assert.fail("second dispatch"));
  assert.equal(lost.writes().length, 1);
});
