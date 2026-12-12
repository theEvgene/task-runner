import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

const ORIGIN = "http://127.0.0.1:8097";
const ISSUE = "/rest/api/2/issue/LEL-42";
const ASSIGN = "/rest/api/2/issue/LEL-42/assignee";

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

// One managed-session fixture: the request log is the only observable state.
function managedFixture({ mode = "ok" } = {}) {
  const state = {
    mode,
    assignee: "old.user",
    statusId: "10206",
    parentKey: null,
    afterWrite: {},
    applied: false,
    puts: 0,
    urls: [],
  };
  const live = () =>
    state.applied ? { ...state, ...state.afterWrite } : state;
  const fetchImpl = async (url, init = {}) => {
    const method = String(init.method ?? "GET").toUpperCase();
    const parsed = new URL(url);
    const path = parsed.pathname;
    state.urls.push(`${method} ${parsed.pathname}${parsed.search}`);
    if (path === "/rest/greenhopper/1.0/xboard/issue/details.json")
      return json({ key: "LEL-42", id: 42, isSubtask: false });
    if (path === ISSUE) {
      const view = live();
      return json({
        key: "LEL-42",
        fields: {
          status: { id: view.statusId },
          assignee: view.assignee ? { name: view.assignee } : null,
          ...(view.parentKey ? { parent: { key: view.parentKey } } : {}),
        },
      });
    }
    if (method === "PUT" && path === ASSIGN) {
      state.puts += 1;
      if (state.mode === "timeout")
        throw new Error("fixture transport timeout");
      if (state.mode === "401" || state.mode === "403")
        return json({ errorMessages: ["denied"] }, Number(state.mode));
      state.assignee = JSON.parse(init.body).name;
      state.applied = true;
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
    dir,
    store: operationStore(dir),
    cleanup: () => rm(dir, { recursive: true, force: true }),
  };
};

test("managed assignment plans, confirms once and reads back exactly", async () => {
  const { store, cleanup } = await mkStore("assign-managed-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planWrite("assign-ok", transport, "assign", {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    assert.equal(plan.state, "AwaitingConfirmation");
    assert.equal(plan.operation.route, "managed");
    assert.equal(state.puts, 0);

    const done = await store.confirm("assign-ok", plan.confirmation, transport);
    assert.equal(done.state, "Completed");
    assert.equal(done.readback.assignee, "new.user");
    assert.equal(done.readback.statusId, "10206");
    assert.equal(state.puts, 1);
    assert.equal(state.assignee, "new.user");
    assert.ok(state.urls.every((entry) => !entry.includes("atl_token")));

    // A replayed confirm returns the published receipt without a new write.
    const replay = await store.confirm(
      "assign-ok",
      plan.confirmation,
      transport
    );
    assert.equal(replay.state, "Completed");
    assert.equal(state.puts, 1);
  } finally {
    await cleanup();
  }
});

test("legacy assignment still uses the captured Atlassian action", async () => {
  const { store, cleanup } = await mkStore("assign-legacy-");
  try {
    const calls = [];
    let assignee = "old.user";
    const transport = {
      origin: ORIGIN,
      atlToken: "legacy-token",
      async request(request) {
        calls.push(request);
        if (request.path.endsWith("/issue/details.json"))
          return { payload: { key: "LEL-42", id: 42, isSubtask: false } };
        if (request.path === ISSUE)
          return {
            payload: {
              key: "LEL-42",
              fields: {
                status: { id: "10206" },
                assignee: { name: assignee },
              },
            },
          };
        if (request.path === "/secure/AssignIssue.jspa") {
          assignee = request.query.assignee;
          return { payload: "assigned" };
        }
        throw new Error(`unexpected ${request.path}`);
      },
    };
    const plan = await store.planWrite("assign-legacy", transport, "assign", {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    assert.equal(plan.operation.route, "legacy");
    const done = await store.confirm(
      "assign-legacy",
      plan.confirmation,
      transport
    );
    assert.equal(done.state, "Completed");
    const [write] = calls.filter((call) => call.mutation);
    assert.equal(write.path, "/secure/AssignIssue.jspa");
    assert.equal(write.query.atl_token, "legacy-token");
    assert.equal(write.query.assignee, "new.user");
  } finally {
    await cleanup();
  }
});

for (const status of ["401", "403"])
  test(`assignment HTTP ${status} records server refusal without replay`, async () => {
    const { store, cleanup } = await mkStore(`assign-${status}-`);
    try {
      const { state, transport } = managedFixture();
      const plan = await store.planWrite(
        `assign-${status}`,
        transport,
        "assign",
        {
          issueKey: "LEL-42",
          assignee: "new.user",
        }
      );
      state.mode = status;
      const failed = await store.confirm(
        `assign-${status}`,
        plan.confirmation,
        transport
      );
      assert.equal(failed.state, "Failed");
      assert.equal(failed.preDispatch, false);
      assert.equal(failed.notApplied, true);
      assert.equal(failed.httpStatus, Number(status));
      assert.equal(state.puts, 1);
      assert.equal(state.assignee, "old.user");
      assert.equal((await store.status(`assign-${status}`)).state, "Failed");
      assert.equal(
        (
          await store.resume(`assign-${status}`, () => {
            throw new Error("must not replay");
          })
        ).state,
        "Failed"
      );
      assert.equal(
        (await store.confirm(`assign-${status}`, plan.confirmation, transport))
          .state,
        "Failed"
      );
      assert.equal(state.puts, 1);
    } finally {
      await cleanup();
    }
  });

test("a timed-out managed assignment stays Unknown and is never replayed", async () => {
  const { store, cleanup } = await mkStore("assign-timeout-");
  try {
    const { state, transport } = managedFixture({ mode: "timeout" });
    const plan = await store.planWrite("assign-timeout", transport, "assign", {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    const unknown = await store.confirm(
      "assign-timeout",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(state.puts, 1);
    assert.equal((await store.status("assign-timeout")).state, "Unknown");

    state.mode = "ok";
    const resumed = await store.resume("assign-timeout", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.equal(resumed.observation.assignee, "old.user");
    assert.equal(state.puts, 1);

    const replayed = await store.confirm(
      "assign-timeout",
      plan.confirmation,
      transport
    );
    assert.equal(replayed.state, "Unknown");
    assert.equal(state.puts, 1);
  } finally {
    await cleanup();
  }
});

test("a mismatched assignment readback stays Unknown", async () => {
  const { store, cleanup } = await mkStore("assign-mismatch-");
  try {
    const { state, transport } = managedFixture();
    state.afterWrite = { assignee: "other.user" };
    const plan = await store.planWrite("assign-mismatch", transport, "assign", {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    const unknown = await store.confirm(
      "assign-mismatch",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(state.puts, 1);
    const resumed = await store.resume("assign-mismatch", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.equal(resumed.observation.assignee, "other.user");
    assert.equal(state.puts, 1);
  } finally {
    await cleanup();
  }
});

test("a binding change between plan and confirm is Stale with no write", async () => {
  const { store, cleanup } = await mkStore("assign-stale-");
  try {
    const { state, transport } = managedFixture();
    const plan = await store.planWrite("assign-stale", transport, "assign", {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    state.statusId = "10217";
    const stale = await store.confirm(
      "assign-stale",
      plan.confirmation,
      transport
    );
    assert.equal(stale.state, "Stale");
    assert.equal(stale.preDispatch, true);
    assert.equal(state.puts, 0);
    assert.equal((await store.status("assign-stale")).state, "Stale");
    assert.equal(
      (await store.resume("assign-stale", () => transport)).state,
      "Stale"
    );
    assert.equal(state.puts, 0);
  } finally {
    await cleanup();
  }
});
