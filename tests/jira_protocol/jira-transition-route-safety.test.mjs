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
  onRead, status = "10001", refusal, expectedPosts = [41, 42], finalStatus = status,
  catalog = statuses,
} = {}) {
  let reads = 0;
  const posts = [];
  const snapshots = new Map();
  const transport = {
    async request({ method, path, json, body }) {
      if (path.endsWith("/issue/details.json")) {
        return { payload: { key: "LEL-42", id: 42, isSubtask: false } };
      }
      if (path.endsWith("/issue/transitions.json")) {
        const count = (snapshots.get(current) ?? 0) + 1;
        snapshots.set(current, count);
        const transitions = structuredClone(flow[current] ?? []);
        onRead?.(current, count, transitions);
        return { payload: { issueId: 42, transitions } };
      }
      if (path === "/rest/api/2/status") {
        reads++;
        return { payload: structuredClone(catalog) };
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

for (const reverse of [false, true]) {
  const review = edge(42, "Code Review", "10221");
  const testing = edge(43, "Testing", "10204");
  const start = edge(41, "Start", "10217");
  const stopped = { expectedPosts: [41], finalStatus: "10217" };
  const conflict = { ...testing, targetStatusName: "Trashed" };

  test(`direct wins despite contradictory rival (reverse=${reverse})`, async () => {
    const direct = edge(42, "Finish", "10001");
    await runRoute("10200", {
      10200: [start],
      10217: reverse ? [conflict, direct] : [direct, conflict],
    });
  });

  test(`normalized destination agrees independently of action (reverse=${reverse})`, async () => {
    const advance = { ...review, name: "Submit", targetStatusName: " CODE   review " };
    const reset = edge(44, "Reset", "10206");
    await runRoute("10200", {
      10200: [start],
      10217: reverse ? [reset, advance] : [advance, reset],
      10221: [edge(45, "Finish", "10001")],
    }, { expectedPosts: [41, 42, 45] });
  });

  test(`duplicate catalog names conflict (reverse=${reverse})`, async () => {
    const catalog = [...statuses, { id: "10204", name: "Trashed" }];
    await runRoute("10200", {
      10200: [start],
      10217: [review, testing],
    }, { ...stopped, catalog: reverse ? catalog.reverse() : catalog,
      refusal: /conflicting status names/ });
  });

  for (const [stage, read] of [["discovery", 1], ["preview", 2], ["confirmation", 3]]) {
    for (const [scenario, rivals, refusal] of [
      ["catalog name", [conflict], /conflicting status names/],
      ["repeated destination name", [
        { ...edge(44, "Reset", "10999"), targetStatusName: "Testing" },
        { ...edge(45, "Continue", "10999"), targetStatusName: "Trashed" },
      ], /conflicting status names/],
      ["repeated destination category", [
        { ...edge(44, "Reset", "10999"), targetStatusCategory: "indeterminate" },
        { ...edge(45, "Continue", "10999"), statusCategory: "new" },
      ], /conflicting status categories/],
    ]) {
      test(`${stage} refuses conflicting ${scenario} (reverse=${reverse})`, async () => {
        let observed = 0;
        await runRoute("10200", { 10200: [start], 10217: [review] }, {
          ...stopped,
          refusal,
          onRead(current, count, items) {
            if (current !== "10217") return;
            observed = count;
            if (count < read) return;
            items.push(...rivals);
            if (reverse) items.reverse();
          },
        });
        assert.equal(observed, read);
      });
    }
  }

  test(`conflicting Testing category cannot select Review (reverse=${reverse})`, async () => {
    const conflict = { ...testing, targetStatusCategory: { key: "new" } };
    await runRoute("10200", {
      10200: [start],
      10217: reverse ? [conflict, review] : [review, conflict],
    }, { ...stopped, refusal: /conflicting status categories/ });
  });

  for (const [stage, read] of [["preview", 2], ["confirmation", 3]]) {
    for (const [scenario, change, refusal] of [
      ["branch", (items) => items.push(testing), /ambiguous next step/],
      ["direct", (items) => items.push(edge(44, "Done", "10001")), /route step changed/],
      ["duplicate id", (items) => items.push(edge(42, "Reset", "10206")), /route step changed/],
      ["terminal", ([item]) => { item.targetStatusCategory = { key: "done" }; },
        /non-target terminal status/],
      ["identity", ([item]) => { item.targetStatus = testing.targetStatus; },
        /route step changed/],
      ["name", ([item]) => { item.name = "Changed"; }, /route step changed/],
    ]) {
      test(`${stage} refuses indirect ${scenario} drift (reverse=${reverse})`, async () => {
        let observed = 0;
        await runRoute("10200", {
          10200: [start],
          10217: [review],
        }, {
          ...stopped,
          refusal,
          onRead(current, count, items) {
            if (current !== "10217") return;
            observed = count;
            if (count !== read) return;
            change(items);
            if (reverse) items.reverse();
          },
        });
        assert.equal(observed, read);
      });
    }
  }
}
