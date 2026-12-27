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
  ["10203", "Trashed", "done"],
  ["10300", "Review", "indeterminate"],
  ["10001", "Done", "done"],
].map(([id, name, key]) => ({ id, name, statusCategory: { key } }));

function edge(id, name, targetStatus) {
  return { id, name, targetStatus, hasTransitionView: false };
}

async function checkRoute(target, flow, expectedPosts) {
  let current = "10200";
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
      if (path === "/rest/api/2/status") return { payload: structuredClone(statuses) };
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
  const options = { issueKey: "LEL-42", status: target };
  const { confirmation } = await planTransitionRoute(transport, options);
  assert.deepEqual(posts, []);
  await transitionToStatus(transport, { ...options, confirm: confirmation });
  assert.deepEqual(posts, expectedPosts);
  assert.equal(current, target);
}

for (const [target, name] of [["10300", "Review"], ["10001", "Done"]]) {
  test(`direct ${name} wins after Start even with a backward transition label`, async () => {
    await checkRoute(target, {
      10200: [edge(39, "Start", "10218"), edge(40, "Trash", "10203")],
      10218: [
        edge(41, "Reset", "10206"),
        edge(42, "Back to development", "10217"),
        edge(43, "Back to development", target),
      ],
    }, [39, 43]);
  });

  test(`route to ${name} allows starting work and advancing to Internal Review`, async () => {
    await checkRoute(target, {
      10200: [edge(39, "Start", "10217"), edge(40, "Trash", "10203")],
      10217: [edge(41, "Reset", "10206"), edge(42, "Continue", "10218")],
      10218: [edge(43, name, target)],
    }, [39, 42, 43]);
  });
}
