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

async function checkRoute(target, flow, expectedPosts, failure, beforeStep) {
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
  const execute = () => transitionToStatus(transport, {
    ...options, confirm: confirmation, beforeStep,
  });
  if (failure) await assert.rejects(execute, failure);
  else await execute();
  assert.deepEqual(posts, expectedPosts);
  assert.equal(current, failure ? "10218" : target);
}

function* permutations(edges) {
  if (!edges.length) yield [];
  for (const edge of edges) {
    for (const rest of permutations(edges.filter((item) => item !== edge))) {
      yield [edge, ...rest];
    }
  }
}

for (const target of ["10300", "10001"]) {
  const cycle = edge(41, "Continue", "10200");
  const rollback = edge(42, "Back to development", "10217");
  const onward = edge(43, "Continue", "10217");
  const direct = edge(44, "Reset", target);
  const reset = edge(45, "Reset", "10206");

  for (const [scenario, choices, expected, failure] of [
    ["sole cycle", [cycle], [39], /possible loop/],
    ["sole rollback", [rollback], [39], /refusing indirect transition to status 10217/],
    ["no survivor", [cycle, rollback, reset], [39], /ambiguous next step/],
    ["direct priority", [cycle, rollback, reset, direct], [39, 44]],
  ]) {
    for (const order of permutations(choices)) {
      const ids = order.map(({ id }) => id).join(",");
      test(`route to ${target} handles ${scenario} in order ${ids}`, async () => {
        await checkRoute(target, {
          10200: [edge(39, "Start", "10218")],
          10218: order,
        }, expected, failure);
      });
    }
  }

  for (const order of permutations([cycle, onward, direct])) {
    const ids = order.map(({ id }) => id).join(",");
    test(`route to ${target} refuses direct action name drift in order ${ids}`, async () => {
      const flow = {
        10200: [edge(39, "Start", "10218")],
        10218: structuredClone(order),
      };
      await checkRoute(target, flow, [39], /route step changed during planning/, ({ index }) => {
        if (index === 1) flow[10218].find(({ id }) => id === 44).name = "Changed";
      });
    });
  }
}
