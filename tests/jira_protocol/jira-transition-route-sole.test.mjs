import assert from "node:assert/strict";
import test from "node:test";
import { JiraProtocolError } from "../../scripts/jira_protocol/protocol.mjs";
import {
  planTransitionRoute,
  transitionToStatus,
} from "../../scripts/jira_protocol/route.mjs";

function createRouteFake({ current, flow, statusNames, statusCatalog }) {
  const fake = {
    current,
    writes: 0,
    catalogReads: 0,
    async request(req) {
      if (req.path.endsWith("/issue/details.json")) {
        return { payload: { key: "LEL-42", id: 42, isSubtask: false } };
      }
      if (req.path.endsWith("/issue/transitions.json")) {
        return {
          payload: {
            issueId: 42,
            transitions: structuredClone(flow[fake.current] ?? []),
          },
        };
      }
      if (req.path === "/rest/api/2/status") {
        fake.catalogReads += 1;
        return { payload: structuredClone(statusCatalog) };
      }
      if (req.path === "/rest/api/2/issue/LEL-42") {
        const cat = statusCatalog.find(
          (s) => String(s.id) === String(fake.current)
        )?.statusCategory;
        return {
          payload: {
            key: "LEL-42",
            id: "42",
            fields: {
              status: {
                id: fake.current,
                name: statusNames[fake.current] ?? "?",
                ...(cat ? { statusCategory: cat } : {}),
              },
              assignee: null,
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
            },
          },
        };
      }
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-42/transitions"
      ) {
        fake.writes += 1;
        const picked = Object.values(flow)
          .flat()
          .find(
            (t) =>
              String(t.id) === String((req.json ?? req.body)?.transition?.id)
          );
        if (picked) fake.current = String(picked.targetStatus);
        return { status: 204, payload: null };
      }
      throw new Error(`Unexpected request: ${req.method ?? "GET"} ${req.path}`);
    },
  };
  return fake;
}

test("planTransitionRoute rejects with 0 writes when sole indirect transition has unknown statusCategory", async () => {
  const fake = createRouteFake({
    current: "10217",
    statusNames: { 10217: "In Progress", 10997: "Mystery", 10001: "Done" },
    statusCatalog: [
      {
        id: "10217",
        name: "In Progress",
        statusCategory: { key: "indeterminate" },
      },
      { id: "10997", name: "Mystery" },
      { id: "10001", name: "Done", statusCategory: { key: "done" } },
    ],
    flow: {
      10217: [
        {
          id: 74,
          name: "Advance",
          targetStatus: "10997",
          targetStatusName: "Mystery",
          hasTransitionView: false,
        },
      ],
    },
  });
  await assert.rejects(
    () => planTransitionRoute(fake, { issueKey: "LEL-42", status: "10001" }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 0);
});

test("transitionToStatus rejects after 1 POST when step 2 sole indirect transition has unknown statusCategory", async () => {
  const fake = createRouteFake({
    current: "10217",
    statusNames: {
      10217: "In Progress",
      10218: "Review",
      10203: "Trashed",
      10998: "Duplicate",
      10001: "Done",
    },
    statusCatalog: [
      {
        id: "10217",
        name: "In Progress",
        statusCategory: { key: "indeterminate" },
      },
      { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
      { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
      { id: "10998", name: "Duplicate" },
      { id: "10001", name: "Done", statusCategory: { key: "done" } },
    ],
    flow: {
      10217: [
        {
          id: 71,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
        {
          id: 72,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 73,
          name: "Mark duplicate",
          targetStatus: "10998",
          targetStatusName: "Duplicate",
          hasTransitionView: false,
        },
      ],
    },
  });
  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "10001",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "10001",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
  assert.equal(fake.current, "10218");
});

test('planTransitionRoute rejects with 0 writes when sole indirect transition has statusCategory key "undefined"', async () => {
  const fake = createRouteFake({
    current: "10217",
    statusNames: { 10217: "In Progress", 10997: "Mystery", 10001: "Done" },
    statusCatalog: [
      {
        id: "10217",
        name: "In Progress",
        statusCategory: { key: "indeterminate" },
      },
      {
        id: "10997",
        name: "Mystery",
        statusCategory: { key: "undefined" },
      },
      { id: "10001", name: "Done", statusCategory: { key: "done" } },
    ],
    flow: {
      10217: [
        {
          id: 74,
          name: "Advance",
          targetStatus: "10997",
          targetStatusName: "Mystery",
          hasTransitionView: false,
        },
      ],
    },
  });
  await assert.rejects(
    () => planTransitionRoute(fake, { issueKey: "LEL-42", status: "10001" }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 0);
});

test('transitionToStatus rejects after 1 POST when step 2 sole transition has statusCategory key "undefined"', async () => {
  const fake = createRouteFake({
    current: "10217",
    statusNames: {
      10217: "In Progress",
      10218: "Review",
      10203: "Trashed",
      10998: "Duplicate",
      10001: "Done",
    },
    statusCatalog: [
      {
        id: "10217",
        name: "In Progress",
        statusCategory: { key: "indeterminate" },
      },
      { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
      { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
      {
        id: "10998",
        name: "Duplicate",
        statusCategory: { key: "undefined" },
      },
      { id: "10001", name: "Done", statusCategory: { key: "done" } },
    ],
    flow: {
      10217: [
        {
          id: 71,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
        {
          id: 72,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 73,
          name: "Mark duplicate",
          targetStatus: "10998",
          targetStatusName: "Duplicate",
          hasTransitionView: false,
        },
      ],
    },
  });
  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "10001",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "10001",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
  assert.equal(fake.current, "10218");
});

test('transitionToStatus rejects after 1 POST when step 2 branches with Trash and Mark duplicate has statusCategory key "undefined"', async () => {
  const fake = createRouteFake({
    current: "10217",
    statusNames: {
      10217: "In Progress",
      10218: "Review",
      10203: "Trashed",
      10998: "Duplicate",
      10001: "Done",
    },
    statusCatalog: [
      {
        id: "10217",
        name: "In Progress",
        statusCategory: { key: "indeterminate" },
      },
      { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
      { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
      {
        id: "10998",
        name: "Duplicate",
        statusCategory: { key: "undefined" },
      },
      { id: "10001", name: "Done", statusCategory: { key: "done" } },
    ],
    flow: {
      10217: [
        {
          id: 71,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
        {
          id: 72,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 72,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
        {
          id: 73,
          name: "Mark duplicate",
          targetStatus: "10998",
          targetStatusName: "Duplicate",
          hasTransitionView: false,
        },
      ],
    },
  });
  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "10001",
  });
  assert.equal(preview.state, "AwaitingConfirmation");
  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "10001",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
  assert.equal(fake.current, "10218");
});

function resetRoute(current, multiple = false) {
  const statuses = [
    ["10200", "Intake", "new"],
    ["10300", "Review", "indeterminate"],
    ["10217", "Development", "indeterminate"],
    ["10218", "Internal Review", "indeterminate"],
    ["10203", "Trashed", "done"],
    ["10206", "To Do", "new"],
    ["10207", "Ready to Develop", "new"],
    ["10001", "Done", "done"],
  ];
  const edge = (id, name, targetStatus) => ({
    id,
    name,
    targetStatus,
    hasTransitionView: false,
  });
  return createRouteFake({
    current,
    statusNames: Object.fromEntries(statuses),
    statusCatalog: statuses.map(([id, name, key]) => ({
      id,
      name,
      statusCategory: { key },
    })),
    flow: {
      10200: [edge(39, "Start", "10217"), edge(40, "Trash", "10203")],
      10217: current === "10200"
        ? [
            edge(45, "Reset", "10206"),
            ...(multiple ? [edge(46, "Continue", "10218")] : []),
          ]
        : [
            edge(41, "Review", "10218"),
            edge(42, "Trash", "10203"),
            edge(43, "Ready to Develop", "10207"),
          ],
      10218: [edge(44, "Reset", "10206")],
    },
  });
}

test("planning refuses a sole Reset on the way to Done", async () => {
  const fake = resetRoute("10218");
  await assert.rejects(
    planTransitionRoute(fake, { issueKey: "LEL-42", status: "10001" }),
    /refusing indirect transition to status 10206/
  );
  assert.equal(fake.writes, 0);
  assert.equal(fake.catalogReads, 1);
});

test("confirmed route to Done posts Review once and refuses Reset", async () => {
  const fake = resetRoute("10217");
  const options = { issueKey: "LEL-42", status: "Done" };
  const { confirmation } = await planTransitionRoute(fake, options);
  assert.equal(fake.catalogReads, 1);
  await assert.rejects(
    transitionToStatus(fake, { ...options, confirm: confirmation }),
    /refusing indirect transition to status 10206/
  );
  assert.equal(fake.writes, 1);
  assert.equal(fake.current, "10218");
  assert.equal(fake.catalogReads, 2);
});

test("explicit To Do target allows Reset without a catalog read", async () => {
  const fake = resetRoute("10218");
  const options = { issueKey: "LEL-42", status: "10206" };
  const { confirmation } = await planTransitionRoute(fake, options);
  await transitionToStatus(fake, { ...options, confirm: confirmation });
  assert.equal(fake.writes, 1);
  assert.equal(fake.current, "10206");
  assert.equal(fake.catalogReads, 0);
});

for (const multiple of [false, true]) {
  test(`route to Review excludes Reset (multiple=${multiple})`, async () => {
    const fake = resetRoute("10200", multiple);
    const options = { issueKey: "LEL-42", status: "10300" };
    const { confirmation } = await planTransitionRoute(fake, options);
    await assert.rejects(
      transitionToStatus(fake, { ...options, confirm: confirmation }),
      /refusing indirect transition to status 10206/
    );
    assert.equal(fake.writes, multiple ? 2 : 1);
    assert.equal(fake.current, multiple ? "10218" : "10217");
    assert.equal(fake.catalogReads, 2);
  });
}

function reviewRollbackRoute(rollback) {
  const statuses = [
    ["10200", "Intake", "new"],
    ["10203", "Trashed", "done"],
    ["10206", "To Do", "new"],
    ["10217", "In Progress", "indeterminate"],
    ["10218", "Internal Review", "indeterminate"],
    ["10300", "Review", "indeterminate"],
  ];
  const statusNames = Object.fromEntries(statuses);
  const edge = (id, name, targetStatus) => ({
    id,
    name,
    targetStatus,
    targetStatusName: statusNames[targetStatus],
    hasTransitionView: false,
  });
  return createRouteFake({
    current: "10200",
    statusNames,
    statusCatalog: statuses.map(([id, name, key]) => ({
      id,
      name,
      statusCategory: { key },
    })),
    flow: {
      10200: [edge(51, "Start", "10218"), edge(52, "Trash", "10203")],
      10218: [edge(53, "Reset", "10206"), edge(54, rollback, "10217")],
      10217: [edge(55, "Return to Internal Review", "10218")],
    },
  });
}

for (const rollback of [
  "Back to development",
  "Back to develop",
  "Back to In Progress",
  "Return to development",
]) {
  test(`confirmed route to Review stops before Reset or ${rollback}`, async () => {
    const fake = reviewRollbackRoute(rollback);
    const options = { issueKey: "LEL-42", status: "10300" };
    const { confirmation } = await planTransitionRoute(fake, options);
    assert.equal(fake.writes, 0);
    await assert.rejects(
      transitionToStatus(fake, { ...options, confirm: confirmation }),
      JiraProtocolError
    );
    assert.equal(fake.writes, 1);
    assert.equal(fake.current, "10218");
  });
}
