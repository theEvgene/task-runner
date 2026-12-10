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
test("local session failure returns a safe CLI error and recovery hint", () => {
  const token = "synthetic-local-session-error-token";
  const result = spawnSync(
    process.execPath,
    [
      cli,
      "read-fields",
      "--mode",
      "lenovo-local",
      "--issue",
      "LEL-1",
      "--fields",
      "parent",
    ],
    {
      encoding: "utf8",
      env: {
        ...process.env,
        JIRA_PROTOCOL_TEST_MODE: "1",
        JIRA_BASE_URL: "https://jira.invalid",
        JIRA_TEST_TOKEN: token,
      },
    }
  );
  assert.ifError(result.error);
  assert.equal(result.status, 1);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.ok, false);
  assert.equal(receipt.error.code, "JIRA_SESSION_TEST_ORIGIN");
  assert.match(receipt.hint, /loopback/);
  assert.ok(!result.stdout.includes(token));
  assert.ok(!result.stderr.includes(token));
});
test("ordered target keeps verified step after lost second response", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-ordered-"));
  let status = "1",
    writes = 0;
  const transport = {
    async request({ path, method, json }) {
      if (method === "POST" && path === "/rest/api/2/issue/LEL-1/transitions") {
        writes++;
        status = writes === 1 ? "4" : "5";
        if (writes === 2) throw new Error("response lost after dispatch");
        assert.deepEqual(json, {
          transition: { id: writes === 1 ? "1" : "2" },
        });
        return { payload: null, response: { status: 204 } };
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
        throw new Error("status routes must not read board data");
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
    assert.equal(plan.firstStep.targetColumn, null);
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
        targetColumn: null,
      },
    ]);
    status = ["5"];
    const malformedReadback = await store.resume("ordered", () => transport);
    assert.equal(malformedReadback.state, "Unknown");
    assert.equal(malformedReadback.observation, undefined);
    status = "5";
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
    {
      encoding: "utf8",
      env: {
        ...process.env,
        JIRA_TEST_TOKEN: "synthetic-runtime-token",
        JIRA_PROTOCOL_TEST_MODE: "1",
        JIRA_BASE_URL: "http://127.0.0.1:1",
      },
    }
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
    columnId = 2,
    columnStatusIds = ["4"],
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
              columns: [
                { id: columnId, name: "Active", statusIds: columnStatusIds },
              ],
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

    loseResponse = false;
    for (const [id, liveColumnId, liveStatusIds] of [
      ["malformed-board-column", [2], ["4"]],
      ["malformed-board-status", 2, [["4"]]],
    ]) {
      columnId = 2;
      columnStatusIds = ["4"];
      const boardPlan = await store.plan(id, transport, args);
      columnId = liveColumnId;
      columnStatusIds = liveStatusIds;
      const refused = await store.confirm(
        id,
        boardPlan.confirmation,
        transport
      );
      assert.equal(refused.state, "Stale", id);
      assert.equal(refused.preDispatch, true, id);
      assert.equal(writes, 2, id);
    }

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
      token: "test-token",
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

test("resume exposes session blocker without changing an unknown operation", async () => {
  const { resumeOperation } = await import("../../scripts/t-jira-store-resume.mjs");
  const { JiraSessionError } = await import("../../scripts/t-jira-session.mjs");
  const unknown = { state: "Unknown", op_id: "one" };
  const error = new JiraSessionError("JIRA_SESSION_MISSING", "Synthetic missing file");
  let transportCalls = 0;
  let publishes = 0;
  for (const kind of ["ordered-target-status", "batch", "subtask", "backlog-epic", "assign", "flag", "comment", "other"]) {
    const plan = { kind, targetStatus: "1", args: { issueKey: "LEL-1" } };
    const store = { async status() { return unknown; } };
    await assert.rejects(resumeOperation.call(
      store, "one",
      () => { transportCalls++; throw error; },
      async (_, name) => name === "plan" ? plan : {},
      async () => { publishes++; }
    ), (actual) => actual === error);
    assert.deepEqual(await store.status(), unknown);
  }
  assert.equal(transportCalls, 8);
  assert.equal(publishes, 0);
  const completed = { state: "Completed", op_id: "one" };
  assert.deepEqual(await resumeOperation.call(
    { async status() { return completed; } }, "one",
    () => assert.fail("offline resume must not construct transport"),
    () => assert.fail("offline resume must not read plan"),
    () => assert.fail("offline resume must not publish")
  ), completed);
});
