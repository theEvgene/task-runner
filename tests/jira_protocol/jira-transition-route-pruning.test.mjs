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
          .find((t) => String(t.id) === String(req.json.transition.id));
        if (!picked) throw new Error("unknown transition in fixture");
        fake.current = String(picked.targetStatus);
        return { payload: null };
      }
      throw new Error(`unexpected request: ${req.method} ${req.path}`);
    },
  };
  return fake;
}

test("route to Done rejects after 1 POST when step 2 has only Trash -> 10203", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10203: "Trashed",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 11,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 12,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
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
});

test("route to Done rejects after 1 POST when step 2 has visited Back to develop and Reset -> 10206 (new)", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10206: "To Do",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    { id: "10206", name: "To Do", statusCategory: { key: "new" } },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 21,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 22,
          name: "Back to develop",
          targetStatus: "10217",
          targetStatusName: "In Progress",
          hasTransitionView: false,
        },
        {
          id: 23,
          name: "Reset",
          targetStatus: "10206",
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
});

test("route to In Progress rejects after 1 POST when step 2 has visited Back to develop and Advance -> 10001 (done)", async () => {
  const statusNames = {
    10200: "Intake",
    10206: "To Do",
    10217: "In Progress",
    10001: "Done",
  };
  const statusCatalog = [
    { id: "10200", name: "Intake", statusCategory: { key: "new" } },
    { id: "10206", name: "To Do", statusCategory: { key: "new" } },
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10200",
    statusNames,
    statusCatalog,
    flow: {
      10200: [
        {
          id: 31,
          name: "Accept",
          targetStatus: "10206",
          targetStatusName: "To Do",
          hasTransitionView: false,
        },
      ],
      10206: [
        {
          id: 32,
          name: "Back to develop",
          targetStatus: "10200",
          targetStatusName: "Intake",
          hasTransitionView: false,
        },
        {
          id: 33,
          name: "Advance",
          targetStatus: "10001",
          hasTransitionView: false,
        },
      ],
    },
  });

  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "10217",
  });
  assert.equal(preview.state, "AwaitingConfirmation");

  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "10217",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
});

test("route to named Done rejects after 1 POST when step 2 has Trash -> 10203 and Reset -> 10206 (new)", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10203: "Trashed",
    10206: "To Do",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    { id: "10206", name: "To Do", statusCategory: { key: "new" } },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 41,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 42,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
        {
          id: 43,
          name: "Reset",
          targetStatus: "10206",
          hasTransitionView: false,
        },
      ],
    },
  });

  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "Done",
  });
  assert.equal(preview.state, "AwaitingConfirmation");

  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "Done",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
});

test("route to named In Progress rejects after 1 POST when step 2 has Trash -> 10203 and Advance -> 10001 (done)", async () => {
  const statusNames = {
    10200: "Intake",
    10206: "To Do",
    10203: "Trashed",
    10217: "In Progress",
    10001: "Done",
  };
  const statusCatalog = [
    { id: "10200", name: "Intake", statusCategory: { key: "new" } },
    { id: "10206", name: "To Do", statusCategory: { key: "new" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10200",
    statusNames,
    statusCatalog,
    flow: {
      10200: [
        {
          id: 51,
          name: "Accept",
          targetStatus: "10206",
          targetStatusName: "To Do",
          hasTransitionView: false,
        },
      ],
      10206: [
        {
          id: 52,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
        {
          id: 53,
          name: "Advance",
          targetStatus: "10001",
          hasTransitionView: false,
        },
      ],
    },
  });

  const preview = await planTransitionRoute(fake, {
    issueKey: "LEL-42",
    status: "In Progress",
  });
  assert.equal(preview.state, "AwaitingConfirmation");

  await assert.rejects(
    () =>
      transitionToStatus(fake, {
        issueKey: "LEL-42",
        status: "In Progress",
        confirm: preview.confirmation,
      }),
    (err) => err instanceof JiraProtocolError
  );
  assert.equal(fake.writes, 1);
});

test("multi-hop forward route to numeric 10001 prunes backward and trash edges with 3 writes", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Code Review",
    10204: "Testing",
    10001: "Done",
    10203: "Trashed",
    10206: "Ready to Develop",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    {
      id: "10218",
      name: "Code Review",
      statusCategory: { key: "indeterminate" },
    },
    {
      id: "10204",
      name: "Testing",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    { id: "10206", name: "Ready to Develop", statusCategory: { key: "new" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 61,
          name: "Trash",
          targetStatus: "10203",
          targetStatusName: "Trashed",
          hasTransitionView: false,
        },
        {
          id: 62,
          name: "Ready to Develop",
          targetStatus: "10206",
          targetStatusName: "Ready to Develop",
          hasTransitionView: false,
        },
        {
          id: 63,
          name: "Send to Code Review",
          targetStatus: "10218",
          targetStatusName: "Code Review",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 64,
          name: "Back to develop",
          targetStatus: "10217",
          targetStatusName: "In Progress",
          hasTransitionView: false,
        },
        {
          id: 65,
          name: "Send to Testing",
          targetStatus: "10204",
          targetStatusName: "Testing",
          hasTransitionView: false,
        },
      ],
      10204: [
        {
          id: 66,
          name: "In Progress",
          targetStatus: "10217",
          targetStatusName: "In Progress",
          hasTransitionView: false,
        },
        {
          id: 67,
          name: "Complete",
          targetStatus: "10001",
          targetStatusName: "Done",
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

  await transitionToStatus(fake, {
    issueKey: "LEL-42",
    status: "10001",
    confirm: preview.confirmation,
  });
  assert.equal(fake.current, "10001");
  assert.equal(fake.writes, 3);
});

test("route to Done rejects after 1 POST when step 2 has Trash -> 10203 and Mark duplicate -> 10998 (done)", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10203: "Trashed",
    10998: "Duplicate",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    { id: "10998", name: "Duplicate", statusCategory: { key: "done" } },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 71,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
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
      10998: [],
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
});

test("planTransitionRoute rejects with ambiguity and 0 writes when a branch target has no statusCategory", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Code Review",
    10204: "Testing",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    {
      id: "10218",
      name: "Code Review",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10204", name: "Testing" },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 81,
          name: "Code Review",
          targetStatus: "10218",
          targetStatusName: "Code Review",
          hasTransitionView: false,
        },
        {
          id: 82,
          name: "Testing",
          targetStatus: "10204",
          targetStatusName: "Testing",
          hasTransitionView: false,
        },
      ],
    },
  });

  await assert.rejects(
    () =>
      planTransitionRoute(fake, {
        issueKey: "LEL-42",
        status: "10001",
      }),
    (err) => err instanceof JiraProtocolError && /ambig/i.test(err.message)
  );
  assert.equal(fake.writes, 0);
});

test("transitionToStatus rejects with ambiguity after 1 POST when step 2 has a target with no statusCategory", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10219: "Ready To Release",
    10204: "Testing",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    {
      id: "10219",
      name: "Ready To Release",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10204", name: "Testing" },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
    flow: {
      10217: [
        {
          id: 91,
          name: "Send to Review",
          targetStatus: "10218",
          targetStatusName: "Review",
          hasTransitionView: false,
        },
      ],
      10218: [
        {
          id: 92,
          name: "Ready To Release",
          targetStatus: "10219",
          targetStatusName: "Ready To Release",
          hasTransitionView: false,
        },
        {
          id: 93,
          name: "Testing",
          targetStatus: "10204",
          targetStatusName: "Testing",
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
    (err) => err instanceof JiraProtocolError && /ambig/i.test(err.message)
  );
  assert.equal(fake.writes, 1);
});

test("route to Done (10001) rejects after 1 POST when Review (10218) only has Mark duplicate (73) -> 10998", async () => {
  const statusNames = {
    10217: "In Progress",
    10218: "Review",
    10203: "Trashed",
    10998: "Duplicate",
    10001: "Done",
  };
  const statusCatalog = [
    {
      id: "10217",
      name: "In Progress",
      statusCategory: { key: "indeterminate" },
    },
    { id: "10218", name: "Review", statusCategory: { key: "indeterminate" } },
    { id: "10203", name: "Trashed", statusCategory: { key: "done" } },
    { id: "10998", name: "Duplicate", statusCategory: { key: "done" } },
    { id: "10001", name: "Done", statusCategory: { key: "done" } },
  ];
  const fake = createRouteFake({
    current: "10217",
    statusNames,
    statusCatalog,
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
