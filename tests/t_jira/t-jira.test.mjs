import { test } from "node:test";
import { strict as assert } from "node:assert";
import { spawnSync } from "node:child_process";
const cli = "scripts/t-jira.mjs";
test("comment confirms dispatch only once", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "comment-"));
  let writes = 0,
    body;
  const transport = {
    async request(request) {
      if (request.method === "POST") {
        writes++;
        body = request.json.body;
        return { payload: { id: "7" } };
      }
      if (request.path.endsWith("/comment"))
        return {
          payload: {
            startAt: 0,
            total: body ? 1 : 0,
            comments: body ? [{ id: "7", body }] : [],
          },
        };
      return { payload: { key: "LEL-1", fields: {} } };
    },
  };
  try {
    const store = operationStore(dir);
    const plan = await store.planComment("one", {
      issueKey: "LEL-1",
      fragments: [{ type: "text", text: "Hello" }],
    });
    await Promise.all([
      store.confirm("one", plan.confirmation, transport),
      store.confirm("one", plan.confirmation, transport),
    ]);
    assert.equal(writes, 1);
    assert.equal((await store.status("one")).state, "Completed");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
function run(...args) {
  return spawnSync(process.execPath, [cli, ...args], { encoding: "utf8" });
}
test("ordered target keeps verified step after lost second response", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-ordered-"));
  let status = "1",
    writes = 0;
  const transport = {
    async request({ path, method }) {
      if (method === "PUT") {
        writes++;
        status = writes === 1 ? "4" : "5";
        if (writes === 2) throw new Error("response lost after dispatch");
        return { payload: {} };
      }
      if (path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 3 } };
      if (path.endsWith("transitions.json"))
        return {
          payload: {
            transitions: [
              {
                id: status === "1" ? 1 : 2,
                name: status === "1" ? "Start" : "Finish",
                targetStatus: status === "1" ? "4" : "5",
                hasTransitionView: false,
                isAvailable: false,
              },
            ],
          },
        };
      if (path.endsWith("allData.json"))
        return {
          payload: {
            rapidViewId: 298290,
            columnsData: {
              columns: [
                { id: 2, name: "Active", statusIds: ["4"] },
                { id: 3, name: "Done", statusIds: ["5"] },
              ],
            },
            issuesData: { issues: [] },
          },
        };
      assert.equal(path, "/rest/api/2/issue/LEL-1");
      return { payload: { key: "LEL-1", fields: { status: { id: status } } } };
    },
  };
  try {
    const store = operationStore(dir);
    const plan = await store.planTarget("ordered", transport, {
      issueKey: "LEL-1",
      via: "4",
      status: "5",
    });
    assert.equal(plan.firstStep.transitionId, 1);
    const results = await Promise.all([
      store.confirm("ordered", plan.confirmation, transport),
      operationStore(dir).confirm("ordered", plan.confirmation, transport),
    ]);
    assert.ok(results.some((result) => result.state === "Unknown"));
    const saved = await store.status("ordered");
    assert.equal(saved.state, "Unknown");
    assert.deepEqual(saved.steps, [
      {
        statusId: "4",
        fromStatus: "1",
        targetStatus: "4",
        transitionId: 1,
        targetColumn: 2,
      },
    ]);
    const resumed = await store.resume("ordered", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.deepEqual(resumed.steps, saved.steps);
    assert.equal(resumed.observation.statusId, "5");
    assert.equal(writes, 2);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
test("help and offline validation", () => {
  assert.ok(JSON.parse(run("--help", "--json").stdout).commands["read-fields"]);
  const result = run(
    "validate",
    "--issue",
    "LEL-1",
    "--fields",
    "summary,status"
  );
  assert.equal(result.status, 0);
  assert.deepEqual(JSON.parse(result.stdout).fields, ["summary", "status"]);
});
test("runtime configuration errors are not invalid requests", () => {
  const result = spawnSync(
    process.execPath,
    [cli, "read-fields", "--issue", "LEL-1", "--fields", "summary"],
    { encoding: "utf8", env: { ...process.env, JIRA_SESSION_COOKIE: "" } }
  );
  assert.equal(result.status, 1);
  assert.equal(JSON.parse(result.stdout).error.code, "RUNTIME_ERROR");
});
test("strict parser rejects unknown and duplicate options", () => {
  for (const args of [
    ["validate", "--bad", "x"],
    ["validate", "--issue", "LEL-1", "--issue", "LEL-2"],
  ]) {
    const result = run(...args);
    assert.equal(result.status, 2);
    assert.equal(JSON.parse(result.stdout).error.code, "INVALID_REQUEST");
  }
});

test("transition claims, verifies, and refuses unsafe replay", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-test-"));
  const issueKey = "LEL-1";
  const args = { issueKey, transitionId: 1, targetColumn: 2 };
  let name = "Start",
    requiresForm = false,
    writes = 0,
    loseResponse = false;
  const transport = {
    async request({ path, method }) {
      if (method === "PUT") {
        assert.match(path, /transitionAndRank$/);
        writes++;
        if (loseResponse) throw new Error("response lost after dispatch");
        return { payload: {} };
      }
      if (path.endsWith("details.json"))
        return { payload: { key: issueKey, id: 3 } };
      if (path.endsWith("transitions.json"))
        return {
          payload: {
            transitions: [
              {
                id: 1,
                name,
                targetStatus: "4",
                hasTransitionView: requiresForm,
                isAvailable: false,
              },
            ],
          },
        };
      if (path.endsWith("allData.json"))
        return {
          payload: {
            rapidViewId: 298290,
            columnsData: {
              columns: [{ id: 2, name: "Active", statusIds: ["4"] }],
            },
            issuesData: { issues: [] },
          },
        };
      assert.equal(path, "/rest/api/2/issue/LEL-1");
      return { payload: { key: issueKey, fields: { status: { id: "4" } } } };
    },
  };
  try {
    const store = operationStore(dir);
    const first = await store.plan("first", transport, args);
    await Promise.all([
      store.confirm("first", first.confirmation, transport),
      operationStore(dir).confirm("first", first.confirmation, transport),
    ]);
    assert.equal((await store.status("first")).readback.statusId, "4");
    assert.equal(writes, 1);

    const uncertain = await store.plan("uncertain", transport, args);
    loseResponse = true;
    assert.equal(
      (await store.confirm("uncertain", uncertain.confirmation, transport))
        .state,
      "Unknown"
    );
    assert.equal(
      (
        await operationStore(dir).confirm(
          "uncertain",
          uncertain.confirmation,
          transport
        )
      ).state,
      "Unknown"
    );
    assert.equal(writes, 2);

    const stale = await store.plan("stale", transport, args);
    name = "Changed";
    assert.equal(
      (await store.confirm("stale", stale.confirmation, transport)).state,
      "Stale"
    );
    assert.equal((await store.status("stale")).state, "Stale");

    requiresForm = true;
    await assert.rejects(store.plan("form", transport, args), /workflow form/);
    assert.equal(writes, 2);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("resume reads loopback Jira after a lost mutation response without another PUT", async () => {
  const { createServer } = await import("node:http");
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const { JiraTransport } =
    await import("../../scripts/jira_protocol/protocol.mjs");
  let writes = 0,
    reads = 0;
  const server = createServer((req, res) => {
    if (req.method === "PUT") {
      writes++;
      req.socket.destroy();
      return;
    }
    let payload;
    if (req.url.includes("details.json")) payload = { key: "LEL-1", id: 3 };
    else if (req.url.includes("transitions.json"))
      payload = {
        transitions: [
          { id: 1, name: "Start", targetStatus: "4", hasTransitionView: false },
        ],
      };
    else if (req.url.includes("allData.json"))
      payload = {
        rapidViewId: 298290,
        columnsData: { columns: [{ id: 2, name: "Active", statusIds: ["4"] }] },
        issuesData: { issues: [] },
      };
    else {
      reads++;
      payload = { key: "LEL-1", fields: { status: { id: "4" } } };
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify(payload));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const dir = await mkdtemp(join(tmpdir(), "t-jira-http-"));
  try {
    const transport = new JiraTransport({
      origin: `http://127.0.0.1:${server.address().port}`,
      cookie: "test",
      allowTestOrigin: true,
    });
    const store = operationStore(dir);
    const plan = await store.plan("lost", transport, {
      issueKey: "LEL-1",
      transitionId: 1,
      targetColumn: 2,
    });
    assert.equal(
      (await store.confirm("lost", plan.confirmation, transport)).state,
      "Unknown"
    );
    const result = await store.resume("lost", () => transport);
    assert.equal(result.state, "Unknown");
    assert.equal(result.observation.targetObserved, true);
    assert.equal(reads, 1);
    assert.equal(writes, 1);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
});

test("planTarget supports direct form-free off-board Trashed 10203 via POST while keeping board-only, --via, and recovery contracts", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const { planTransitionRoute } =
    await import("../../scripts/jira_protocol/route.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-trashed-"));
  let status = "10206",
    hasForm = false,
    directTrashed = true,
    onBoardTrashed = false,
    losePost = false,
    puts = 0;
  const posts = [];
  const transport = {
    async request(req) {
      if (req.method === "PUT") {
        puts += 1;
        return { payload: {} };
      }
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-1/transitions"
      ) {
        posts.push(req);
        status = "10203";
        if (losePost) {
          losePost = false;
          throw new Error("response lost after dispatch");
        }
        return { payload: null, response: { status: 204 } };
      }
      if (req.path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 1 } };
      if (req.path.endsWith("transitions.json"))
        return {
          payload: {
            transitions: directTrashed
              ? [
                  {
                    id: 61,
                    name: "Trashed",
                    targetStatus: "10203",
                    hasTransitionView: hasForm,
                  },
                ]
              : [
                  {
                    id: 41,
                    name: "In Progress",
                    targetStatus: "10217",
                    hasTransitionView: false,
                  },
                ],
          },
        };
      if (req.path.endsWith("allData.json"))
        return {
          payload: {
            rapidViewId: 298290,
            columnsData: {
              columns: [
                { id: 2, name: "To Do", statusIds: ["10206"] },
                { id: 3, name: "Active", statusIds: ["10217"] },
                ...(onBoardTrashed
                  ? [{ id: 9, name: "Trashed", statusIds: ["10203"] }]
                  : []),
              ],
            },
            issuesData: { issues: [] },
          },
        };
      if (req.path === "/rest/api/2/status")
        return {
          payload: [
            { id: "10206", name: "To Do" },
            { id: "10217", name: "In Progress" },
            { id: "10203", name: "Trashed" },
            { id: "10999", name: "Archived" },
          ],
        };
      assert.equal(req.path, "/rest/api/2/issue/LEL-1");
      return {
        payload: {
          key: "LEL-1",
          fields: {
            status: {
              id: status,
              name: status === "10203" ? "Trashed" : "To Do",
            },
          },
        },
      };
    },
  };
  try {
    const store = operationStore(dir);
    const idPlan = await store.planTarget("trash-id", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    assert.equal(idPlan.state, "AwaitingConfirmation");
    assert.equal(idPlan.routeResolution, "direct");
    assert.equal(idPlan.firstStep.transitionId, 61);
    assert.equal(idPlan.firstStep.targetColumn, null);
    assert.equal(posts.length, 0);

    const results = await Promise.all([
      store.confirm("trash-id", idPlan.confirmation, transport),
      operationStore(dir).confirm("trash-id", idPlan.confirmation, transport),
    ]);
    assert.ok(results.some((r) => r.state === "Completed"));
    assert.equal((await store.status("trash-id")).readback.statusId, "10203");
    assert.equal(
      (await store.confirm("trash-id", idPlan.confirmation, transport)).state,
      "Completed"
    );
    assert.equal(posts.length, 1);
    assert.equal(puts, 0);
    assert.deepEqual(posts[0].json, { transition: { id: "61" } });
    assert.equal(posts[0].expect, "text");
    assert.equal(posts[0].mutation, true);

    status = "10206";
    const namePlan = await store.planTarget("trash-name", transport, {
      issueKey: "LEL-1",
      status: "  trashed ",
    });
    assert.equal(namePlan.target.statusId, "10203");
    assert.equal(
      (await store.confirm("trash-name", namePlan.confirmation, transport))
        .readback.statusId,
      "10203"
    );
    assert.equal(posts.length, 2);

    status = "10206";
    await assert.rejects(
      planTransitionRoute(transport, { issueKey: "LEL-1", status: "10203" }),
      /not on board/
    );
    await assert.rejects(
      store.planTarget("off-id", transport, {
        issueKey: "LEL-1",
        status: "10999",
      }),
      /not on board/
    );
    await assert.rejects(
      store.planTarget("off-name", transport, {
        issueKey: "LEL-1",
        status: "Archived",
      }),
      /no board status named/
    );
    await assert.rejects(
      store.planTarget("via-off", transport, {
        issueKey: "LEL-1",
        via: "10203",
        status: "10217",
      }),
      /not on board/
    );
    hasForm = true;
    await assert.rejects(
      store.planTarget("formed", transport, {
        issueKey: "LEL-1",
        status: "10203",
      }),
      /workflow form/
    );
    hasForm = false;
    directTrashed = false;
    await assert.rejects(
      store.planTarget("non-direct", transport, {
        issueKey: "LEL-1",
        status: "10203",
      }),
      /no direct transition to status 10203/
    );

    onBoardTrashed = true;
    const viaOnBoard = await store.planTarget("via-onboard", transport, {
      issueKey: "LEL-1",
      via: "10217",
      status: "10203",
    });
    assert.equal(viaOnBoard.state, "AwaitingConfirmation");
    assert.equal(viaOnBoard.firstStep.targetColumn, 3);
    directTrashed = true;
    const directOnBoard = await store.planTarget("direct-onboard", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    assert.equal(directOnBoard.firstStep.targetColumn, 9);

    onBoardTrashed = false;
    const revalPlan = await store.planTarget("trash-reval", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    onBoardTrashed = true;
    assert.equal(
      (await store.confirm("trash-reval", revalPlan.confirmation, transport))
        .state,
      "Stale"
    );
    assert.equal(posts.length, 2);

    onBoardTrashed = false;
    const lostPlan = await store.planTarget("trash-lost", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    losePost = true;
    assert.equal(
      (await store.confirm("trash-lost", lostPlan.confirmation, transport))
        .state,
      "Unknown"
    );
    const resumed = await store.resume("trash-lost", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.equal(resumed.observation.statusId, "10203");
    assert.equal(resumed.observation.targetObserved, true);
    assert.equal(posts.length, 3);
    assert.equal(puts, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
