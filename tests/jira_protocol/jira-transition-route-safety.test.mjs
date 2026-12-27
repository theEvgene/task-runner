import assert from "node:assert/strict";
import test from "node:test";
import {
  planTransitionRoute,
  transitionToStatus,
} from "../../scripts/jira_protocol/route.mjs";

const statuses = [
  ["10200", "Intake", "new"],
  ["10217", "In Progress", "indeterminate"],
  ["10218", "Internal Review", "indeterminate"],
  ["10206", "To Do", "new"],
  ["10219", "Development", "indeterminate"],
  ["10220", "Assigned", "indeterminate"],

  ["10221", "Code Review", "indeterminate"],
  ["10204", "Testing", "indeterminate"],
  ["10222", "Ready To Release", "indeterminate"],
  ["10001", "Done", "done"],
].map(([id, name, key]) => ({ id, name, statusCategory: { key } }));

function edge(id, name, targetStatus) {
  return { id, name, targetStatus, hasTransitionView: false };
}

async function runRoute(current, flow, {
  status = "10001", refusal, expectedPosts = [41, 42], finalStatus = status,
} = {}) {
  let reads = 0;
  const posts = [];
  const transport = {
    async request({ method, path, json, body }) {
      if (path.endsWith("/issue/details.json")) {
        return { payload: { key: "LEL-42", id: 42, isSubtask: false } };
      }
      if (path.endsWith("/issue/transitions.json")) {
        return {
          payload: { issueId: 42, transitions: structuredClone(flow[current] ?? []) },
        };
      }
      if (path === "/rest/api/2/status") {
        reads++;
        return { payload: structuredClone(statuses) };
      }
      if (path === "/rest/api/2/issue/LEL-42") {
        return {
          payload: {
            key: "LEL-42",
            id: "42",
            fields: {
              status: statuses.find((status) => status.id === current),
              assignee: null,
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
            },
          },
        };
      }
      if (method === "POST" && path === "/rest/api/2/issue/LEL-42/transitions") {
        const id = Number((json ?? body).transition.id);
        posts.push(id);
        const picked = flow[current]?.find((item) => item.id === id);
        assert.ok(picked, `Unexpected transition ${id} from ${current}`);
        current = picked.targetStatus;
        return { status: 204, payload: null };
      }
      throw new Error(`Unexpected request: ${method} ${path}`);
    },
  };
  const options = { issueKey: "LEL-42", status };
  const { confirmation } = await planTransitionRoute(transport, options);
  assert.deepEqual(posts, []);

  const run = transitionToStatus(transport, { ...options, confirm: confirmation });
  if (refusal) await assert.rejects(run, refusal);
  else await run;
  assert.deepEqual(posts, expectedPosts);
  assert.equal(current, finalStatus);
  assert.equal(reads, 2);
}

for (const name of ["Send back for fixes", "Rework", "Return for changes", "Continue"]) {
  for (const reset of [false, true]) {
    test(`Internal Review refuses ${name} to Development (reset=${reset})`, async () => {
      await runRoute("10200", {
        10200: [edge(39, "Start", "10218")],
        10218: [
          ...(reset ? [edge(40, "Reset", "10206")] : []),
          edge(41, name, "10219"),
        ],
        10219: [edge(42, "Finish", "10001")],
      }, {
        refusal: /without forward evidence/,
        expectedPosts: [39],
        finalStatus: "10218",
      });
    });
  }
}

test("Assigned can advance to In Progress on the way to Done", async () => {
  await runRoute("10220", {
    10220: [edge(41, "Start", "10217")],
    10217: [edge(42, "Finish", "10001")],
  });
});

for (const trash of [false, true]) {
  test(`one confirmation reaches Done through Testing and Ready To Release (trash=${trash})`, async () => {
    await runRoute("10217", {
      10217: [edge(31, "Code Review", "10221")],
      10221: [edge(32, "Testing", "10204")],
      10204: [
        ...(trash ? [edge(35, "Trash", "10203")] : []),
        edge(33, "Ready To Release", "10222"),
      ],
      10222: [edge(34, "Done", "10001")],
    }, { expectedPosts: [31, 32, 33, 34] });
  });
}

test("backward route refuses a terminal catalog entry despite inline indeterminate", async () => {
  await runRoute("10204", {
    10204: [edge(201, "Review", "10218")],
    10218: [{
      ...edge(203, "Close", "10001"),
      targetStatusCategory: { key: "indeterminate" },
    }],
  }, {
    status: "10206",
    refusal: /non-target terminal status 10001/,
    expectedPosts: [201],
    finalStatus: "10218",
  });
});
