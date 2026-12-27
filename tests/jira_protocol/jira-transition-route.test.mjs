import assert from "node:assert/strict";
import test from "node:test";
import { redactSecrets } from "../../scripts/jira_protocol/protocol.mjs";
import { JiraProtocolError } from "../../scripts/jira_protocol/protocol.mjs";
import { assertHandoffClean } from "../../scripts/jira_protocol/handoff.mjs";
import {
  ROUTE_MAX_STEPS,
  planTransitionRoute,
  transitionToStatus,
} from "../../scripts/jira_protocol/route.mjs";

const STATUS_NAMES = {
  10206: "To Do",
  10204: "Testing",
  10217: "In Progress",
  10218: "Review",
};

const STATUS_CATALOG = Object.entries(STATUS_NAMES).map(([id, name]) => ({
  id: String(id),
  name,
  statusCategory: { key: String(id) === "10206" ? "new" : "indeterminate" },
}));

class RouteFake {
  constructor(flow, options = {}) {
    this.flow = flow;
    this.current = "10206";
    this.writes = 0;
    this.transitionReads = 0;
    this.boardReads = 0;
    this.failReadsAfterWrites = Infinity;
    this.calls = [];
    this.statusCatalog =
      options.statusCatalog !== undefined
        ? options.statusCatalog
        : structuredClone(STATUS_CATALOG);
  }

  transitionById(id) {
    for (const list of Object.values(this.flow)) {
      const found = (list ?? []).find((item) => String(item.id) === String(id));
      if (found) return found;
    }
    return null;
  }

  async request(request) {
    this.calls.push(request);
    if (request.path.endsWith("/issue/details.json"))
      return { payload: { key: "LEL-42", id: 42, isSubtask: false } };
    if (request.path.endsWith("/issue/transitions.json")) {
      this.transitionReads += 1;
      return {
        payload: {
          issueId: 42,
          transitions: structuredClone(this.flow[this.current] ?? []),
        },
      };
    }
    if (request.path.endsWith("/work/allData.json")) {
      this.boardReads += 1;
      throw new Error("status routes must not read board data");
    }
    if (request.path === "/rest/api/2/status")
      return { payload: structuredClone(this.statusCatalog) };
    if (request.path === "/rest/api/2/issue/LEL-42") {
      if (this.writes > this.failReadsAfterWrites)
        throw new JiraProtocolError("fixture readback offline");
      return {
        payload: {
          key: "LEL-42",
          id: "42",
          fields: {
            status: {
              id: this.current,
              name: STATUS_NAMES[this.current] ?? this.statusCatalog.find(
                (entry) => String(entry.id) === this.current
              )?.name ?? "?",
              ...(this.statusCatalog.find(
                (s) => String(s.id) === String(this.current)
              )?.statusCategory
                ? {
                    statusCategory: this.statusCatalog.find(
                      (s) => String(s.id) === String(this.current)
                    ).statusCategory,
                  }
                : {}),
            },
            assignee: null,
            project: { id: "10848", key: "LEL" },
            issuetype: { id: "10100", name: "Task" },
          },
        },
      };
    }
    if (
      request.method === "POST" &&
      request.path === "/rest/api/2/issue/LEL-42/transitions"
    ) {
      this.writes += 1;
      const picked = this.transitionById(request.json.transition.id);
      if (!picked) throw new Error("unknown transition in fixture");
      this.current = String(picked.targetStatus);
      return { payload: null, response: { status: 204 } };
    }
    throw new Error(`unexpected request ${request.path}`);
  }

  mutations() {
    return this.calls.filter(
      (call) =>
        call.method === "POST" &&
        String(call.path ?? "").endsWith("/transitions")
    );
  }
}

function hop(id, name, targetStatus, form = false) {
  return { id, name, targetStatus, hasTransitionView: form };
}

test("direct route plans one status step and completes with POST readback", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "lel-42",
    status: "10217",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.operation.targetStatus, "10217");
  assert.equal(preview.firstStep.transitionId, 41);
  assert.equal(preview.firstStep.targetColumn, null);
  assert.equal(preview.routeResolution, "direct");
  assert.equal(transport.mutations().length, 0);
  assert.equal(transport.boardReads, 0);
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "10217",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.writes, 1);
  assert.equal(done.steps.length, 1);
  assert.equal(done.steps[0].toStatus, "10217");
  assert.equal(assertHandoffClean(done.handoff), true);
  const stepEvidence = done.handoff.find(
    (entry) => entry.stage === "route_step"
  );
  assert.equal(stepEvidence.method, "POST");
  assert.equal(stepEvidence.path, "/rest/api/2/issue/LEL-42/transitions");
  assert.doesNotMatch(JSON.stringify(redactSecrets(done)), /cookie/i);
  assert.equal(transport.boardReads, 0);
});

test("multi-step route resolves each step live and verifies every hop", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [hop(42, "To Review", "10218")],
    10218: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10218",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.firstStep.transitionId, 41);
  assert.equal(preview.routeResolution, "live-stepwise");
  const readsBefore = transport.transitionReads;
  assert.ok(readsBefore >= 1);
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "10218",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.writes, 2);
  assert.deepEqual(
    done.steps.map((entry) => entry.toStatus),
    ["10217", "10218"]
  );
  assert.ok(transport.transitionReads > readsBefore);
  assert.equal(assertHandoffClean(done.handoff), true);
  assert.equal(transport.boardReads, 0);
});

test("off-board target and intermediate statuses route without board data", async () => {
  // The incident shape: Code Review offers Testing 10204, which is absent
  // from the board. Testing then offers no second transition.
  const transport = new RouteFake({
    10532: [hop(861, "Testing", "10204")],
    10204: [],
  });
  transport.current = "10532";
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10204",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.routeResolution, "direct");
  assert.equal(preview.firstStep.transitionId, 861);
  assert.equal(preview.firstStep.targetColumn, null);
  assert.equal(transport.boardReads, 0);

  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "10204",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.writes, 1);
  assert.equal(done.steps[0].toStatus, "10204");

  const blocked = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10218",
  }).catch((error) => error);
  assert.match(
    blocked.message,
    /no transition is currently available from status 10204/
  );
  assert.equal(transport.writes, 1);
});

test("already-reached status completes without any write", async () => {
  const transport = new RouteFake({ 10206: [hop(41, "In", "10217")] });
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "10206",
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.alreadyInStatus, true);
  assert.equal(done.writes, 0);
  assert.equal(transport.mutations().length, 0);
});

test("stale live state invalidates the confirmation without writing", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10217",
  });
  transport.flow["10206"][0].name = "Renamed transition";
  const second = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "10217",
    confirm: preview.confirmation,
  });
  assert.equal(second.state, "AwaitingConfirmation");
  assert.notEqual(second.confirmation, preview.confirmation);
  assert.equal(transport.mutations().length, 0);
});

test("changes after confirmation revalidation stop before a write", async () => {
  for (const change of ["state", "step"]) {
    const transport = new RouteFake({
      10206: [hop(41, "In Progress", "10217")],
      10217: [hop(42, "To Review", "10218")],
    });
    const preview = await planTransitionRoute(transport, {
      issueKey: "LEL-42",
      status: "10218",
    });
    const request = transport.request.bind(transport);
    let stateReads = 0;
    let transitionReads = 0;
    transport.request = async (call) => {
      if (
        call.path === "/rest/api/2/issue/LEL-42" &&
        ++stateReads === 2 &&
        change === "state"
      )
        transport.current = "10217";
      if (
        call.path.endsWith("/issue/transitions.json") &&
        ++transitionReads === 2 &&
        change === "step"
      )
        transport.flow["10206"] = [hop(43, "Changed", "10217")];
      return request(call);
    };
    await assert.rejects(
      transitionToStatus(transport, {
        issueKey: "LEL-42",
        status: "10218",
        confirm: preview.confirmation,
      }),
      /changed after confirmation/
    );
    assert.equal(transport.mutations().length, 0);
  }
});

test("unknown outcome stops the route after verified steps without retry", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [hop(42, "To Review", "10218")],
    10218: [],
  });
  transport.failReadsAfterWrites = 1;
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10218",
  });
  await assert.rejects(
    transitionToStatus(transport, {
      issueKey: "LEL-42",
      status: "10218",
      confirm: preview.confirmation,
    }),
    (error) => {
      assert.match(error.message, /stopped after 1 verified step/);
      return true;
    }
  );
  assert.equal(transport.mutations().length, 2);
});

test("unreachable, ambiguous, and form-only routes fail with no write", async () => {
  const unreachable = new RouteFake({ 10206: [] });
  await assert.rejects(
    planTransitionRoute(unreachable, { issueKey: "LEL-42", status: "99999" }),
    /no transition is currently available/
  );
  assert.equal(unreachable.mutations().length, 0);

  const none = new RouteFake({ 10206: [] });
  await assert.rejects(
    planTransitionRoute(none, { issueKey: "LEL-42", status: "10217" }),
    /no transition is currently available/
  );

  const formed = new RouteFake({
    10206: [hop(41, "Needs Form", "10217", true)],
  });
  await assert.rejects(
    planTransitionRoute(formed, { issueKey: "LEL-42", status: "10217" }),
    /workflow form/
  );

  const ambiguous = new RouteFake({
    10206: [hop(41, "A", "10217"), hop(43, "B", "10217")],
  });
  await assert.rejects(
    planTransitionRoute(ambiguous, { issueKey: "LEL-42", status: "10218" }),
    /no direct transition to status 10218/
  );
  await assert.rejects(
    planTransitionRoute(
      new RouteFake({
        10206: [hop(41, "A", "10217"), hop(44, "B", "10217")],
      }),
      { issueKey: "LEL-42", status: "10217" }
    ),
    /several transitions reach status 10217.*only when the status maps to a board column/
  );

  const looping = new RouteFake({
    10206: [hop(41, "Forth", "10217")],
    10217: [hop(42, "Back", "10206")],
    10218: [],
  });
  const preview = await planTransitionRoute(looping, {
    issueKey: "LEL-42",
    status: "10218",
  });
  await assert.rejects(
    transitionToStatus(looping, {
      issueKey: "LEL-42",
      status: "10218",
      confirm: preview.confirmation,
    }),
    /possible loop/
  );
});

test("status must be a live status id or unambiguous name", async () => {
  const transport = new RouteFake({ 10206: [] });
  for (const bad of ["0", "", "10.5", "   "])
    await assert.rejects(
      planTransitionRoute(transport, { issueKey: "LEL-42", status: bad }),
      /status must be a Jira status id or unambiguous status name/
    );
  await assert.rejects(
    planTransitionRoute(transport, { issueKey: "LEL-42", status: "Done" }),
    /no live status named/
  );
  assert.equal(transport.mutations().length, 0);
  assert.ok(ROUTE_MAX_STEPS >= 2);
});

test("step limit guards a route that never arrives", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "Forth", "10217")],
    10217: [hop(42, "Onward", "10218")],
    10218: [hop(43, "Away", "10217")],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "10218",
  });
  await assert.rejects(
    transitionToStatus(transport, {
      issueKey: "LEL-42",
      status: "10218",
      confirm: preview.confirmation,
      maxSteps: 1,
    }),
    /within 1 step/
  );
  assert.equal(transport.mutations().length, 1);
});

test("named target resolves case-insensitively and completes direct", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "  in PROGRESS ",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.operation.targetStatus, "10217");
  assert.equal(preview.target.statusId, "10217");
  assert.equal(transport.mutations().length, 0);
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "  in PROGRESS ",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.writes, 1);
  assert.equal(done.steps[0].toStatus, "10217");
  assert.equal(assertHandoffClean(done.handoff), true);
});

test("named off-board target resolves without board membership", async () => {
  const transport = new RouteFake({
    10206: [hop(861, "Testing", "10204")],
    10204: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: " testing ",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.operation.targetStatus, "10204");
  assert.equal(preview.routeResolution, "direct");
  assert.equal(transport.boardReads, 0);
});

test("named multi-step route discovers the later step live", async () => {
  const transport = new RouteFake({
    10206: [hop(41, "In Progress", "10217")],
    10217: [hop(42, "To Review", "10218")],
    10218: [],
  });
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "Review",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.operation.targetStatus, "10218");
  assert.equal(preview.routeResolution, "live-stepwise");
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "Review",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.deepEqual(
    done.steps.map((entry) => entry.toStatus),
    ["10217", "10218"]
  );
});

test("named already-reached status completes without a write", async () => {
  const transport = new RouteFake({ 10206: [hop(41, "In", "10217")] });
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "TO do",
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.alreadyInStatus, true);
  assert.equal(done.writes, 0);
  assert.equal(transport.mutations().length, 0);
});

test("ambiguous named target stops with no write", async () => {
  const transport = new RouteFake(
    { 10206: [hop(41, "In Progress", "10217")] },
    {
      statusCatalog: [
        { id: "10217", name: "Review" },
        { id: "10218", name: "review " },
      ],
    }
  );
  await assert.rejects(
    planTransitionRoute(transport, { issueKey: "LEL-42", status: "Review" }),
    /ambiguous status name/
  );
  assert.equal(transport.mutations().length, 0);
});

test("forward route to Done prunes backward and trash edges", async () => {
  const transport = new RouteFake(
    {
      10217: [
        hop(101, "Code Review", "10218"),
        hop(102, "Trashed", "10999"),
        hop(103, "Ready to Develop", "10206"),
      ],
      10218: [
        hop(104, "Testing", "10204"),
        hop(105, "Back to develop", "10217"),
        hop(106, "Trashed", "10999"),
      ],
      10204: [
        hop(107, "Done", "10001"),
        hop(108, "In Progress", "10217"),
        hop(109, "Back to develop", "10217"),
      ],
      10001: [],
    },
    {
      statusCatalog: [
        ...STATUS_CATALOG.map((item) =>
          ["10217", "10218", "10204"].includes(item.id)
            ? { ...item, statusCategory: { key: "indeterminate" } }
            : item
        ),
        { id: "10999", name: "Trashed", statusCategory: { key: "done" } },
        { id: "10001", name: "Done", statusCategory: { key: "done" } },
      ],
    }
  );
  transport.current = "10217";
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "Done",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.firstStep.transitionId, 101);
  assert.equal(preview.firstStep.targetStatus, "10218");
  const done = await transitionToStatus(transport, {
    issueKey: "LEL-42",
    status: "Done",
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.writes, 3);
  assert.deepEqual(
    done.steps.map((entry) => entry.toStatus),
    ["10218", "10204", "10001"]
  );
});

test("forward pruning fails closed when 2 genuine forward branches remain", async () => {
  const transport = new RouteFake(
    {
      10217: [
        hop(101, "Code Review", "10218"),
        hop(102, "Testing", "10204"),
        hop(103, "Trashed", "10999"),
      ],
    },
    {
      statusCatalog: [
        ...STATUS_CATALOG.map((item) =>
          ["10217", "10218", "10204"].includes(item.id)
            ? { ...item, statusCategory: { key: "indeterminate" } }
            : item
        ),
        { id: "10001", name: "Done", statusCategory: { key: "done" } },
      ],
    }
  );
  transport.current = "10217";
  await assert.rejects(
    planTransitionRoute(transport, { issueKey: "LEL-42", status: "Done" }),
    /ambiguous next step/
  );
  assert.equal(transport.mutations().length, 0);
});

test("step 2 Trash without name stops after 1 POST", async () => {
  const transport = new RouteFake(
    {
      10217: [hop(101, "Code Review", "10218")],
      10218: [hop(105, "Back to develop", "10217"), hop(106, "Trash", "10203")],
    },
    {
      statusCatalog: [
        ...STATUS_CATALOG.map((item) =>
          ["10217", "10218", "10204"].includes(item.id)
            ? { ...item, statusCategory: { key: "indeterminate" } }
            : item
        ),
        { id: "10001", name: "Done", statusCategory: { key: "done" } },
      ],
    }
  );
  transport.current = "10217";
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "Done",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.firstStep.transitionId, 101);
  await assert.rejects(
    transitionToStatus(transport, {
      issueKey: "LEL-42",
      status: "Done",
      confirm: preview.confirmation,
    }),
    /revisited|ambiguous next step|no.*route|not reachable/i
  );
  assert.equal(transport.mutations().length, 1);
});

test("backward route to To Do stops with ambiguity (1 POST)", async () => {
  const transport = new RouteFake(
    {
      10204: [hop(201, "Review", "10218")],
      10218: [hop(202, "Reopen", "10201"), hop(203, "Close", "10001")],
    },
    {
      statusCatalog: [
        { id: "10206", name: "To Do", statusCategory: { key: "new" } },
        { id: "10204", name: "Testing" },
        { id: "10217", name: "In Progress" },
        {
          id: "10218",
          name: "Review",
          statusCategory: { key: "indeterminate" },
        },
        { id: "10201", name: "Open" },
        { id: "10001", name: "Done", statusCategory: { key: "done" } },
      ],
    }
  );
  transport.current = "10204";
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "To Do",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.firstStep.transitionId, 201);
  await assert.rejects(
    transitionToStatus(transport, {
      issueKey: "LEL-42",
      status: "To Do",
      confirm: preview.confirmation,
    }),
    /ambiguous next step/
  );
  assert.equal(transport.mutations().length, 1);
});

test("indeterminate target stops before Close -> Done (1 POST)", async () => {
  const transport = new RouteFake(
    {
      10200: [hop(301, "To Do", "10206")],
      10206: [hop(302, "Back to develop", "10200"), hop(303, "Close", "10001")],
    },
    {
      statusCatalog: [
        { id: "10200", name: "Intake", statusCategory: { key: "new" } },
        { id: "10206", name: "To Do", statusCategory: { key: "new" } },
        {
          id: "10217",
          name: "In Progress",
          statusCategory: { key: "indeterminate" },
        },
        { id: "10001", name: "Done", statusCategory: { key: "done" } },
      ],
    }
  );
  transport.current = "10200";
  const preview = await planTransitionRoute(transport, {
    issueKey: "LEL-42",
    status: "In Progress",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  assert.equal(preview.firstStep.transitionId, 301);
  await assert.rejects(
    transitionToStatus(transport, {
      issueKey: "LEL-42",
      status: "In Progress",
      confirm: preview.confirmation,
    }),
    /revisited|ambiguous next step|no.*route|not reachable/i
  );
  assert.equal(transport.mutations().length, 1);
});
