import assert from "node:assert/strict";
import test from "node:test";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
} from "../../scripts/jira_protocol/protocol.mjs";
import { assignIssue } from "../../scripts/jira_protocol/operations-assign.mjs";

function assignmentState(overrides = {}) {
  return {
    key: "LEL-42",
    id: 42,
    statusId: "10206",
    assignee: "old.user",
    parentKey: null,
    afterWrite: {},
    applied: false,
    failWith: undefined,
    ...overrides,
  };
}

// Live state as Jira would report it: after a successful write the fixture may
// present a divergent view so exact-readback checks are exercised.
function liveFields(state) {
  const view = state.applied ? { ...state, ...state.afterWrite } : state;
  return {
    status: view.statusId ? { id: view.statusId } : undefined,
    assignee:
      view.assignee === null || view.assignee === undefined
        ? null
        : { name: view.assignee },
    ...(view.parentKey ? { parent: { key: view.parentKey } } : {}),
  };
}

function assignmentTransport(
  state,
  { managedAuth = false, atlToken = "test-token" } = {}
) {
  const calls = [];
  const transport = {
    ...(managedAuth ? { managedAuth: true } : {}),
    ...(atlToken === undefined ? {} : { atlToken }),
    calls,
    async request(request) {
      calls.push(request);
      const method = String(request.method ?? "GET").toUpperCase();
      if (request.path.endsWith("/issue/details.json"))
        return { payload: { key: state.key, id: state.id, isSubtask: false } };
      if (request.path === `/rest/api/2/issue/${state.key}`)
        return { payload: { key: state.key, fields: liveFields(state) } };
      if (
        method === "PUT" &&
        request.path === `/rest/api/2/issue/${state.key}/assignee`
      ) {
        if (state.failWith !== undefined)
          throw new JiraProtocolError(`Jira returned HTTP ${state.failWith}`, {
            status: state.failWith,
          });
        state.assignee = request.json.name;
        state.applied = true;
        return { payload: null };
      }
      if (request.path === "/secure/AssignIssue.jspa") {
        if (state.failWith !== undefined)
          throw new JiraProtocolError(`Jira returned HTTP ${state.failWith}`, {
            status: state.failWith,
          });
        state.assignee = request.query.assignee;
        state.applied = true;
        return { payload: "assigned" };
      }
      throw new Error(`unexpected ${method} ${request.path}`);
    },
  };
  return { transport, calls };
}

const mutations = (calls) => calls.filter((call) => call.mutation === true);

test("legacy assignment keeps the token action and exact readback", async () => {
  const state = assignmentState({ assignee: null });
  const { transport, calls } = assignmentTransport(state);
  const plan = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
  });
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(plan.operation.route, "legacy");
  assert.deepEqual(plan.operation.current, {
    assignee: null,
    statusId: "10206",
    parentKey: null,
  });
  assert.equal(mutations(calls).length, 0);

  const done = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
    confirm: plan.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.deepEqual(done.readback, {
    assignee: "new.user",
    statusId: "10206",
    parentKey: null,
  });
  const [write] = mutations(calls);
  assert.equal(write.path, "/secure/AssignIssue.jspa");
  assert.deepEqual(write.query, {
    atl_token: "test-token",
    id: 42,
    assignee: "new.user",
  });
  assert.equal(
    calls.some(
      (call) => String(call.path).endsWith("/assignee") && call.method === "PUT"
    ),
    false
  );
});

test("managed assignment is a tokenless REST PUT by login", async () => {
  const state = assignmentState();
  const { transport, calls } = assignmentTransport(state, {
    managedAuth: true,
    atlToken: undefined,
  });
  const plan = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
  });
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(plan.operation.route, "managed");

  const done = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
    confirm: plan.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.readback.assignee, "new.user");
  const [write] = mutations(calls);
  assert.equal(write.method, "PUT");
  assert.equal(write.path, "/rest/api/2/issue/LEL-42/assignee");
  assert.deepEqual(write.json, { name: "new.user" });
  assert.equal(write.query, undefined);
  assert.equal(write.expect, "text");
  assert.doesNotMatch(JSON.stringify(calls), /atl_token/);
});

for (const status of [401, 403])
  for (const managed of [false, true])
    test(`${managed ? "managed" : "legacy"} assignment HTTP ${status} is not applied`, async () => {
      const state = assignmentState({ failWith: status });
      const { transport, calls } = assignmentTransport(state, {
        managedAuth: managed,
        atlToken: managed ? undefined : "test-token",
      });
      const plan = await assignIssue(transport, {
        issueKey: "LEL-42",
        assignee: "new.user",
      });
      await assert.rejects(
        assignIssue(transport, {
          issueKey: "LEL-42",
          assignee: "new.user",
          confirm: plan.confirmation,
        }),
        (error) => {
          assert.ok(error instanceof JiraProtocolError);
          assert.equal(error.status, status);
          assert.equal(error.notApplied, true);
          return true;
        }
      );
      assert.equal(state.assignee, "old.user");
      assert.equal(mutations(calls).length, 1);
    });

test("assignment readback must confirm the login exactly", async () => {
  const state = assignmentState({
    afterWrite: { assignee: "other.user" },
  });
  const { transport } = assignmentTransport(state, { managedAuth: true });
  const plan = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
  });
  await assert.rejects(
    assignIssue(transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
      confirm: plan.confirmation,
    }),
    JiraAmbiguousOutcome
  );
});

test("assignment readback rejects a changed status or parent", async () => {
  for (const [label, afterWrite] of [
    ["status", { statusId: "10217" }],
    ["parent", { parentKey: "LEL-7" }],
  ]) {
    const state = assignmentState({ afterWrite });
    const { transport } = assignmentTransport(state, { managedAuth: true });
    const plan = await assignIssue(transport, {
      issueKey: "LEL-42",
      assignee: "new.user",
    });
    await assert.rejects(
      assignIssue(transport, {
        issueKey: "LEL-42",
        assignee: "new.user",
        confirm: plan.confirmation,
      }),
      JiraAmbiguousOutcome,
      label
    );
  }
});

test("a changed binding rejects the plan before any assignment write", async () => {
  const state = assignmentState();
  const { transport, calls } = assignmentTransport(state);
  const plan = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
  });
  state.statusId = "10217";
  const changed = await assignIssue(transport, {
    issueKey: "LEL-42",
    assignee: "new.user",
    confirm: plan.confirmation,
  });
  assert.equal(changed.state, "AwaitingConfirmation");
  assert.notEqual(changed.confirmation, plan.confirmation);
  assert.equal(changed.operation.current.statusId, "10217");
  assert.equal(mutations(calls).length, 0);
});

test("assignment rejects a non-login assignee before reading the issue", async () => {
  const state = assignmentState();
  const { transport, calls } = assignmentTransport(state);
  await assert.rejects(
    assignIssue(transport, { issueKey: "LEL-42", assignee: "bad login!" }),
    /assignee must be a Jira login/
  );
  assert.equal(calls.length, 0);
});
