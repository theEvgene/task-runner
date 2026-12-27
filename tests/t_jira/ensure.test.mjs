import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

const ORIGIN = "http://127.0.0.1:8097";
const ISSUE = "/rest/api/2/issue/LEL-42";
const ASSIGN = "/rest/api/2/issue/LEL-42/assignee";
const TRANSITIONS = "/rest/api/2/issue/LEL-42/transitions";

const STATUSES = {
  10200: { id: "10200", name: "Open", statusCategory: { key: "new" } },
  10203: { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
  10206: { id: "10206", name: "To Do", statusCategory: { key: "new" } },
  10217: {
    id: "10217",
    name: "Development",
    statusCategory: { key: "indeterminate" },
  },
  10300: {
    id: "10300",
    name: "Review",
    statusCategory: { key: "indeterminate" },
  },
};

const TRANSITION_TABLE = {
  10206: [
    { id: 41, name: "Start", targetStatus: 10217, hasTransitionView: false },
  ],
  10217: [
    { id: 51, name: "Submit", targetStatus: 10300, hasTransitionView: false },
  ],
  10300: [],
};

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function managedFixture({
  assignee = "old.user",
  statusId = "10206",
  transitions = TRANSITION_TABLE,
} = {}) {
  const state = {
    assignee,
    statusId,
    self: "new.user",
    mode: "ok",
    failReadTransitionsAtStatus: null,
    ignoreAssign: false,
    applyThenTimeoutTransition: false,
    puts: 0,
    posts: 0,
    postedIds: [],
    mutations: 0,
    urls: [],
  };
  const fetchImpl = async (url, init = {}) => {
    const method = String(init.method ?? "GET").toUpperCase();
    const parsed = new URL(url);
    const path = parsed.pathname;
    state.urls.push(`${method} ${parsed.pathname}${parsed.search}`);
    if (path === "/rest/api/2/myself") return json({ name: state.self });
    if (path === "/rest/api/2/status") return json(Object.values(STATUSES));
    if (path === "/rest/greenhopper/1.0/xboard/issue/details.json")
      return json({ key: "LEL-42", id: 42, isSubtask: false });
    if (path === "/rest/greenhopper/1.0/xboard/issue/transitions.json") {
      if (state.failReadTransitionsAtStatus === state.statusId)
        return json({ errorMessages: ["read failed"] }, 500);
      return json({ transitions: transitions[state.statusId] ?? [] });
    }
    if (path === ISSUE) {
      return json({
        key: "LEL-42",
        id: "42",
        fields: {
          status: STATUSES[state.statusId],
          assignee: state.assignee ? { name: state.assignee } : null,
          project: { id: "10848", key: "LEL" },
          issuetype: { id: "10100", name: "Task" },
        },
      });
    }
    if (method === "PUT" && path === ASSIGN) {
      state.mutations += 1;
      state.puts += 1;
      if (state.mode === "timeoutAssign")
        throw new Error("fixture transport timeout");
      if (state.mode === "ignoreAssign")
        return new Response(null, { status: 204 });
      state.assignee = JSON.parse(init.body).name;
      return new Response(null, { status: 204 });
    }
    if (method === "POST" && path === TRANSITIONS) {
      state.mutations += 1;
      state.posts += 1;
      const body = JSON.parse(init.body);
      state.postedIds.push(Number(body.transition.id));
      if (state.mode === "timeoutTransitionBefore")
        throw new Error("fixture transport timeout");
      const options = transitions[state.statusId] ?? [];
      const chosen = options.find(
        (item) => String(item.id) === String(body.transition?.id)
      );
      if (!chosen) return json({ errorMessages: ["no transition"] }, 400);
      state.statusId = String(chosen.targetStatus);
      if (state.applyThenTimeoutTransition) {
        state.applyThenTimeoutTransition = false;
        throw new Error("fixture response lost after write");
      }
      return new Response(null, { status: 204 });
    }
    return new Response("unexpected fixture request", { status: 404 });
  };
  const transport = new JiraTransport({
    origin: ORIGIN,
    cookie: "fixture=synthetic",
    allowTestOrigin: true,
    timeoutMs: 20,
    fetchImpl,
  });
  transport.managedAuth = true;
  return { state, transport };
}

const mkStore = async (prefix) => {
  const dir = await mkdtemp(join(tmpdir(), prefix));
  return {
    store: operationStore(dir),
    cleanup: () => rm(dir, { recursive: true, force: true }),
  };
};

test("ensure no-op completes with writes 0 and skips already satisfied targets", async () => {
  const { store, cleanup } = await mkStore("ensure-noop-");
  try {
    const { state, transport } = managedFixture({
      assignee: "new.user",
      statusId: "10300",
    });
    const plan = await store.planEnsure("ensure-noop", transport, {
      issueKey: "LEL-42",
      assignee: "me",
      status: "Review",
    });
    assert.equal(plan.state, "Completed");
    assert.equal(plan.writes, 0);
    assert.equal(plan.alreadySatisfied, true);
    assert.equal(plan.operation.assignee.resolved, "new.user");
    assert.deepEqual(plan.skipped.map((item) => item.kind).sort(), [
      "assign",
      "transition",
    ]);
    assert.equal(state.mutations, 0);
    const receipt = await store.status("ensure-noop");
    assert.equal(receipt.state, "Completed");
    assert.equal(receipt.writes, 0);
    const replay = await store.confirm("ensure-noop", "ignored", transport);
    assert.equal(replay.state, "Completed");
    assert.equal(state.mutations, 0);
  } finally {
    await cleanup();
  }
});

test("ensure plans resolved me plus multi-step status and confirms once", async () => {
  const { store, cleanup } = await mkStore("ensure-main-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-main", transport, {
      issueKey: "LEL-42",
      assignee: "me",
      status: "Review",
    });
    assert.equal(plan.state, "AwaitingConfirmation");
    assert.equal(plan.operation.assignee.requested, "me");
    assert.equal(plan.operation.assignee.resolved, "new.user");
    assert.equal(plan.operation.status.targetStatusId, "10300");
    assert.deepEqual(plan.actions, ["assign", "transition"]);
    assert.equal(state.mutations, 0);
    const profileRead = state.urls.find((entry) =>
      entry.includes("/rest/api/2/myself")
    );
    assert.ok(profileRead);

    const done = await store.confirm(
      "ensure-main",
      plan.confirmation,
      transport
    );
    assert.equal(done.state, "Completed");
    assert.equal(done.readback.assignee, "new.user");
    assert.equal(done.readback.statusId, "10300");
    assert.equal(done.writes, 3);
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 2);

    const replay = await store.confirm(
      "ensure-main",
      plan.confirmation,
      transport
    );
    assert.equal(replay.state, "Completed");
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 2);
  } finally {
    await cleanup();
  }
});

test("ensure skips an already satisfied target and executes only the remaining action", async () => {
  const { store, cleanup } = await mkStore("ensure-skip-");
  try {
    const { state, transport } = managedFixture({ statusId: "10300" });
    const plan = await store.planEnsure("ensure-skip", transport, {
      issueKey: "LEL-42",
      assignee: "me",
      status: "Review",
    });
    assert.equal(plan.state, "AwaitingConfirmation");
    assert.deepEqual(plan.actions, ["assign"]);
    assert.deepEqual(plan.skipped, [
      {
        kind: "transition",
        reason: "already-in-status",
        statusId: "10300",
        statusName: "Review",
      },
    ]);
    const done = await store.confirm(
      "ensure-skip",
      plan.confirmation,
      transport
    );
    assert.equal(done.state, "Completed");
    assert.equal(done.writes, 1);
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 0);
  } finally {
    await cleanup();
  }
});

test("ensure stale state before dispatch is recorded without any write", async () => {
  const { store, cleanup } = await mkStore("ensure-stale-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-stale", transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
      status: "Review",
    });
    state.statusId = "10217";
    const stale = await store.confirm(
      "ensure-stale",
      plan.confirmation,
      transport
    );
    assert.equal(stale.state, "Stale");
    assert.equal(stale.preDispatch, true);
    assert.equal(state.mutations, 0);
  } finally {
    await cleanup();
  }
});

test("ensure partial failure stays Unknown and resume continues only unattempted steps", async () => {
  const { store, cleanup } = await mkStore("ensure-resume-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-resume", transport, {
      issueKey: "LEL-42",
      assignee: "me",
      status: "Review",
    });
    state.failReadTransitionsAtStatus = "10217";
    const unknown = await store.confirm(
      "ensure-resume",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(state.assignee, "new.user");
    assert.equal(state.statusId, "10217");
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 1);
    const status = await store.status("ensure-resume");
    assert.equal(status.state, "Unknown");
    assert.equal(status.steps.length, 1);

    state.failReadTransitionsAtStatus = null;
    const resumed = await store.resume("ensure-resume", () => transport);
    assert.equal(resumed.state, "Completed");
    assert.equal(resumed.readback.assignee, "new.user");
    assert.equal(resumed.readback.statusId, "10300");
    assert.equal(resumed.writes, 1);
    assert.equal(resumed.steps.length, 2);
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 2);
  } finally {
    await cleanup();
  }
});

for (const initial of ["10206", "10200"]) {
  test(`ensure from ${initial} never resumes through Reset to 10206`, async () => {
    const { store, cleanup } = await mkStore("ensure-reset-");
    try {
      const { state, transport } = managedFixture({
        statusId: initial,
        transitions: {
          [initial]: [
            ...TRANSITION_TABLE[10206],
            { id: 40, name: "Trash", targetStatus: 10203, hasTransitionView: false },
          ],
          10217: [
            { id: 45, name: "Reset", targetStatus: 10206, hasTransitionView: false },
          ],
        },
      });
      const id = "ensure-reset";
      const plan = await store.planEnsure(id, transport, {
        issueKey: "LEL-42",
        status: "Review",
      });
      const confirmed = await store.confirm(id, plan.confirmation, transport);
      assert.equal(confirmed.state, "Unknown");
      assert.equal(confirmed.steps.length, 1);
      assert.equal(state.statusId, "10217");
      assert.deepEqual(state.postedIds, [41]);
      for (const observed of ["10217", "10217", initial]) {
        state.statusId = observed;
        const resumed = await store.resume(id, () => transport);
        assert.equal(resumed.state, "Unknown");
        assert.match(resumed.message, /confirm a new ensure operation/);
        assert.deepEqual(state.postedIds, [41]);
      }
    } finally {
      await cleanup();
    }
  });
}

test("ensure resume reconciles already applied state with writes 0 and no replay", async () => {
  const { store, cleanup } = await mkStore("ensure-reconcile-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-reconcile", transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
      status: "Development",
    });
    state.applyThenTimeoutTransition = true;
    const unknown = await store.confirm(
      "ensure-reconcile",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(state.assignee, "new.user");
    assert.equal(state.statusId, "10217");
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 1);

    const resumed = await store.resume("ensure-reconcile", () => transport);
    assert.equal(resumed.state, "Completed");
    assert.equal(resumed.writes, 0);
    assert.equal(resumed.reconciliation.state, "success");
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 1);
  } finally {
    await cleanup();
  }
});

test("ensure pending transition intent is never replayed on resume", async () => {
  const { store, cleanup } = await mkStore("ensure-pending-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-pending", transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
      status: "Development",
    });
    state.mode = "timeoutTransitionBefore";
    const unknown = await store.confirm(
      "ensure-pending",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(state.assignee, "new.user");
    assert.equal(state.statusId, "10206");

    state.mode = "ok";
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const resumed = await store.resume("ensure-pending", () => transport);
      assert.equal(resumed.state, "Unknown");
      assert.match(resumed.message, /never replay a transition/);
      assert.deepEqual(state.postedIds, [41]);
    }
    assert.equal(state.puts, 1);
    assert.equal(state.posts, 1);
  } finally {
    await cleanup();
  }
});

test("ensure assignment readback mismatch stays Unknown and is never replayed", async () => {
  const { store, cleanup } = await mkStore("ensure-assign-mismatch-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planEnsure("ensure-assign-mismatch", transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    state.mode = "ignoreAssign";
    const unknown = await store.confirm(
      "ensure-assign-mismatch",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    state.mode = "ok";
    const resumed = await store.resume(
      "ensure-assign-mismatch",
      () => transport
    );
    assert.equal(resumed.state, "Unknown");
    assert.match(resumed.message, /never replay the assignment/);
    assert.equal(state.puts, 1);
  } finally {
    await cleanup();
  }
});

test("ensure validate and help work offline and reject invalid requests", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "ensure-cli-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = {
    ...process.env,
    JIRA_SESSION_COOKIE: "",
    T_JIRA_STATE_DIR: join(dir, "state"),
    T_JIRA_CHUNK_DIR: join(dir, "chunks"),
    T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
  };
  const run = (args) => {
    const res = spawnSync(process.execPath, ["scripts/t-jira.mjs", ...args], {
      encoding: "utf8",
      env,
    });
    let body = null;
    try {
      body = JSON.parse(res.stdout);
    } catch {}
    return { status: res.status, body };
  };
  const ok = run([
    "validate",
    "--target-command",
    "ensure",
    "--op-id",
    "ensure-cli",
    "--issue",
    "LEL-4423",
    "--assignee",
    "me",
    "--status",
    "Review",
  ]);
  assert.equal(ok.status, 0);
  assert.equal(ok.body.ok, true);
  assert.equal(ok.body.normalized.assignee, "me");
  assert.equal(ok.body.normalized.status, "Review");

  const missing = run([
    "validate",
    "--target-command",
    "ensure",
    "--op-id",
    "ensure-cli",
    "--issue",
    "LEL-4423",
  ]);
  assert.equal(missing.status, 2);
  assert.equal(missing.body.error.code, "INVALID_REQUEST");

  const badAssignee = run([
    "validate",
    "--target-command",
    "ensure",
    "--op-id",
    "ensure-cli",
    "--issue",
    "LEL-4423",
    "--assignee",
    "not a login",
  ]);
  assert.equal(badAssignee.status, 2);

  const help = run(["ensure", "--help", "--json"]);
  assert.equal(help.status, 0);
  assert.deepEqual(help.body.commands.ensure.required_options, [
    "op-id",
    "issue",
  ]);
  assert.ok(help.body.workflows.some((w) => w.name === "ensure-issue-state"));
});
