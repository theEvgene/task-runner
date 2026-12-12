import { test } from "node:test";
import { strict as assert } from "node:assert";
import { existsSync } from "node:fs";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { normalizeSummary } from "../../scripts/jira_protocol/batch-parse.mjs";
import { JiraProtocolError } from "../../scripts/jira_protocol/protocol.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

function subtaskMeta(extraFields = {}) {
  return {
    projects: [
      {
        key: "LEL",
        id: "10848",
        issuetypes: [
          { id: "10100", name: "Task", subtask: false, fields: {} },
          {
            id: "10101",
            name: "Sub-task",
            subtask: true,
            fields: {
              summary: { name: "Summary", required: true },
              parent: { name: "Parent", required: true },
              description: { name: "Description", required: false },
              ...extraFields,
            },
          },
        ],
      },
    ],
  };
}

function makeSubtaskTransport({
  failMeta401 = false,
  losePost = false,
  extraFields = {},
} = {}) {
  let writes = 0;
  let seq = 100;
  const created = new Map();
  const state = { failMeta401, losePost, extraFields };
  const transport = {
    origin: "https://jira3.tcsbank.ru",
    async request(req) {
      if (req.path === "/rest/api/2/issue/createmeta") {
        if (state.failMeta401)
          throw new JiraProtocolError("Jira returned HTTP 401", {
            status: 401,
          });
        return { payload: subtaskMeta(state.extraFields) };
      }
      if (req.method === "POST" && req.path === "/rest/api/2/issue") {
        writes += 1;
        if (state.losePost) throw new Error("response lost after dispatch");
        seq += 1;
        const key = `LEL-${seq}`;
        created.set(key, req.json.fields);
        return { payload: { key, id: String(seq) }, response: { status: 201 } };
      }
      if (req.path === "/rest/api/2/issue/LEL-42") {
        return {
          payload: {
            key: "LEL-42",
            id: "42",
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
              subtasks: [...created.entries()].map(([key, fields]) => ({
                key,
                fields: { summary: fields.summary },
              })),
            },
          },
        };
      }
      const match = /^\/rest\/api\/2\/issue\/(LEL-\d+)$/.exec(req.path ?? "");
      if (match && created.has(match[1])) {
        const fields = created.get(match[1]);
        return {
          payload: {
            key: match[1],
            id: match[1].slice(4),
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10101", name: "Sub-task" },
              parent: { key: "LEL-42", id: "42" },
              summary: fields.summary,
            },
          },
        };
      }
      throw new Error(`unexpected ${req.method ?? "GET"} ${req.path}`);
    },
  };
  return { transport, state, getWrites: () => writes };
}

test("401 before write and nonmutating POST fail durably without Unknown, while lost write stays Unknown", async () => {
  const dir = await mkdtemp(join(tmpdir(), "store-pre-vs-post-"));
  try {
    const store = operationStore(dir);
    const sub = makeSubtaskTransport();
    const plan401 = await store.planSubtask("sub-401", sub.transport, {
      parent: "LEL-42",
      summary: "Alpha",
    });
    sub.state.failMeta401 = true;
    const failed = await store.confirm(
      "sub-401",
      plan401.confirmation,
      sub.transport
    );
    assert.equal(failed.state, "Failed");
    assert.equal(failed.preDispatch, true);
    assert.equal(failed.httpStatus, 401);
    assert.equal(sub.getWrites(), 0);
    assert.equal(existsSync(join(dir, "sub-401.dispatch.json")), false);
    assert.equal((await store.status("sub-401")).state, "Failed");
    assert.equal(
      (
        await store.resume("sub-401", () => {
          throw new Error("must not replay");
        })
      ).state,
      "Failed"
    );
    assert.equal(
      (await store.confirm("sub-401", plan401.confirmation, sub.transport))
        .state,
      "Failed"
    );
    assert.equal(sub.getWrites(), 0);

    let epicWrites = 0;
    let failQuickCreateDefault401 = false;
    const epicTransport = {
      origin: "https://jira3.tcsbank.ru",
      async request(req) {
        if (req.path === "/secure/QuickCreateIssue!default.jspa") {
          if (failQuickCreateDefault401)
            throw new JiraProtocolError("Jira returned HTTP 401", {
              status: 401,
            });
          return {
            payload: {
              atl_token: "tok",
              formToken: "ft",
              fields: [
                {
                  id: "summary",
                  label: "Summary",
                  required: true,
                  editHtml: '<input name="summary">',
                },
                {
                  id: "customfield_10104",
                  label: "Epic Name",
                  required: false,
                  editHtml: '<input name="customfield_10104">',
                },
              ],
            },
          };
        }
        if (req.path === "/secure/QuickCreateIssue.jspa") {
          epicWrites += 1;
          return { payload: { issueKey: "LEL-99" } };
        }
        throw new Error(`unexpected ${req.path}`);
      },
    };
    const epicPlan = await store.planBacklogIssue("epic-401", epicTransport, {
      summary: "Epic One",
    });
    failQuickCreateDefault401 = true;
    const epicFailed = await store.confirm(
      "epic-401",
      epicPlan.confirmation,
      epicTransport
    );
    assert.equal(epicFailed.state, "Failed");
    assert.equal(epicFailed.preDispatch, true);
    assert.equal((await store.status("epic-401")).state, "Failed");
    assert.equal(epicWrites, 0);

    const lost = makeSubtaskTransport({ losePost: true });
    const planLost = await store.planSubtask("sub-lost", lost.transport, {
      parent: "LEL-42",
      summary: "Beta",
    });
    const unknown = await store.confirm(
      "sub-lost",
      planLost.confirmation,
      lost.transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(existsSync(join(dir, "sub-lost.dispatch.json")), true);
    assert.equal((await store.status("sub-lost")).state, "Unknown");
    assert.equal(
      (
        await operationStore(dir).confirm(
          "sub-lost",
          planLost.confirmation,
          lost.transport
        )
      ).state,
      "Unknown"
    );
    assert.equal(lost.getWrites(), 1);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("missing auth, drift, missing required fields, concurrency, and crash-unknown", async () => {
  const dir = await mkdtemp(join(tmpdir(), "store-pre-cases-"));
  try {
    const store = operationStore(dir);
    let assignWrites = 0;
    const assignTransport = {
      atlToken: "tok",
      async request(req) {
        if (req.path === "/rest/greenhopper/1.0/xboard/issue/details.json")
          return { payload: { key: "LEL-1", id: 1, isSubtask: false } };
        if (!req.mutation && req.path === "/rest/api/2/issue/LEL-1")
          return {
            payload: {
              key: "LEL-1",
              fields: {
                status: { id: "10206" },
                assignee: null,
                parent: null,
              },
            },
          };
        if (req.mutation) assignWrites += 1;
        throw new Error(`unexpected ${req.path}`);
      },
    };
    const assignPlan = await store.planWrite(
      "assign-auth",
      assignTransport,
      "assign",
      { issueKey: "LEL-1", assignee: "alice" }
    );
    delete assignTransport.atlToken;
    assert.equal(
      (
        await store.confirm(
          "assign-auth",
          assignPlan.confirmation,
          assignTransport
        )
      ).state,
      "Failed"
    );
    assert.equal((await store.status("assign-auth")).state, "Failed");
    assert.equal(assignWrites, 0);

    const drift = makeSubtaskTransport();
    const driftPlan = await store.planSubtask("sub-drift", drift.transport, {
      parent: "LEL-42",
      summary: "Drift",
    });
    drift.state.extraFields = {
      customfield_1: { name: "Extra", required: false },
    };
    assert.equal(
      (
        await store.confirm(
          "sub-drift",
          driftPlan.confirmation,
          drift.transport
        )
      ).state,
      "Stale"
    );
    assert.equal((await store.status("sub-drift")).state, "Stale");
    assert.equal(drift.getWrites(), 0);

    const missing = makeSubtaskTransport();
    const missingPlan = await store.planSubtask(
      "sub-missing",
      missing.transport,
      { parent: "LEL-42", summary: "Missing" }
    );
    missing.state.extraFields = {
      customfield_2: { name: "Required Field", required: true },
    };
    assert.equal(
      (
        await store.confirm(
          "sub-missing",
          missingPlan.confirmation,
          missing.transport
        )
      ).state,
      "MissingRequiredFields"
    );
    assert.equal(
      (await store.status("sub-missing")).state,
      "MissingRequiredFields"
    );
    assert.equal(missing.getWrites(), 0);

    let metaCalls = 0;
    const conc = makeSubtaskTransport();
    const concPlan = await store.planSubtask("conc-401", conc.transport, {
      parent: "LEL-42",
      summary: "Conc",
    });
    const delayed401 = {
      origin: "https://jira3.tcsbank.ru",
      async request(req) {
        if (req.path === "/rest/api/2/issue/createmeta") {
          metaCalls += 1;
          await new Promise((resolve) => setTimeout(resolve, 20));
          throw new JiraProtocolError("Jira returned HTTP 401", {
            status: 401,
          });
        }
        return conc.transport.request(req);
      },
    };
    await Promise.all([
      store.confirm("conc-401", concPlan.confirmation, delayed401),
      operationStore(dir).confirm(
        "conc-401",
        concPlan.confirmation,
        delayed401
      ),
    ]);
    assert.equal(metaCalls, 1);
    assert.equal((await store.status("conc-401")).state, "Failed");

    await writeFile(
      join(dir, "crash.plan.json"),
      JSON.stringify({
        kind: "subtask",
        args: { parent: "LEL-42", summary: "Crash" },
        operation: {
          parentKey: "LEL-42",
          issueTypeId: "10101",
          fields: { summary: "Crash" },
        },
        confirmation: "abc",
      })
    );
    await writeFile(
      join(dir, "crash.claim.json"),
      JSON.stringify({ claimed: true })
    );
    assert.equal((await store.status("crash")).state, "Unknown");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("batch resume completes race-safely when all exact known keys verify, and stays partial otherwise", async () => {
  const dir = await mkdtemp(join(tmpdir(), "store-batch-resume-"));
  try {
    const store = operationStore(dir);
    let deadSecondRead = true;
    let deadSecondPost = false;
    let writes = 0;
    let seq = 100;
    const created = new Map();
    const transport = {
      origin: "https://jira3.tcsbank.ru",
      async request(req) {
        if (req.path === "/rest/api/2/issue/createmeta")
          return { payload: subtaskMeta() };
        if (req.method === "POST" && req.path === "/rest/api/2/issue") {
          writes += 1;
          if (deadSecondPost && writes === 2)
            throw new Error("lost post response");
          seq += 1;
          const key = `LEL-${seq}`;
          created.set(key, req.json.fields);
          return {
            payload: { key, id: String(seq) },
            response: { status: 201 },
          };
        }
        if (req.path === "/rest/api/2/issue/LEL-42") {
          return {
            payload: {
              key: "LEL-42",
              id: "42",
              fields: {
                project: { id: "10848", key: "LEL" },
                issuetype: { id: "10100", name: "Task" },
                subtasks: [...created.entries()].map(([key, fields]) => ({
                  key,
                  fields: { summary: fields.summary },
                })),
              },
            },
          };
        }
        const match = /^\/rest\/api\/2\/issue\/(LEL-\d+)$/.exec(req.path ?? "");
        if (match && created.has(match[1])) {
          if (deadSecondRead && match[1] === "LEL-102")
            throw new JiraProtocolError("readback offline");
          const fields = created.get(match[1]);
          return {
            payload: {
              key: match[1],
              id: match[1].slice(4),
              fields: {
                project: { id: "10848", key: "LEL" },
                issuetype: { id: "10101", name: "Sub-task" },
                parent: { key: "LEL-42", id: "42" },
                summary: fields.summary,
              },
            },
          };
        }
        throw new Error(`unexpected ${req.path}`);
      },
    };

    const items = ["One", "Two"].map((summary) => ({
      summary,
      normalized: normalizeSummary(summary),
    }));
    const plan = await store.planBatch("batch-complete", transport, {
      parent: "LEL-42",
      items,
    });
    assert.equal(
      (await store.confirm("batch-complete", plan.confirmation, transport))
        .state,
      "Unknown"
    );
    assert.equal(writes, 2);

    deadSecondRead = false;
    const [r1, r2] = await Promise.all([
      store.resume("batch-complete", () => transport),
      operationStore(dir).resume("batch-complete", () => transport),
    ]);
    assert.equal(r1.state, "Completed");
    assert.equal(r2.state, "Completed");
    assert.equal(r1.reconciliation.state, "success");
    assert.equal(writes, 2);
    assert.equal((await store.status("batch-complete")).state, "Completed");
    assert.equal(
      (
        await store.resume("batch-complete", () => {
          throw new Error("must not call");
        })
      ).state,
      "Completed"
    );
    assert.equal(
      (await store.confirm("batch-complete", plan.confirmation, transport))
        .state,
      "Completed"
    );
    assert.equal(writes, 2);

    created.clear();
    writes = 0;
    seq = 200;
    deadSecondPost = true;
    const partialPlan = await store.planBatch("batch-partial", transport, {
      parent: "LEL-42",
      items,
    });
    assert.equal(
      (
        await store.confirm(
          "batch-partial",
          partialPlan.confirmation,
          transport
        )
      ).state,
      "Unknown"
    );
    const partialResumed = await store.resume("batch-partial", () => transport);
    assert.equal(partialResumed.state, "Unknown");
    assert.equal(partialResumed.reconciliation.state, "partial");
    assert.equal((await store.status("batch-partial")).state, "Unknown");
    assert.equal(writes, 2);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("immediate no-op planBatch and planTarget Completed receipts are retrieved by status", async () => {
  const dir = await mkdtemp(join(tmpdir(), "store-noop-"));
  try {
    const store = operationStore(dir);
    let writes = 0;
    const transport = {
      origin: "https://jira3.tcsbank.ru",
      async request(req) {
        if (req.mutation) writes += 1;
        if (req.path === "/rest/api/2/issue/createmeta")
          return { payload: subtaskMeta() };
        if (req.path === "/rest/api/2/issue/LEL-42") {
          return {
            payload: {
              key: "LEL-42",
              id: "42",
              fields: {
                project: { id: "10848", key: "LEL" },
                issuetype: { id: "10100", name: "Task" },
                subtasks: [{ key: "LEL-101", fields: { summary: "Existing" } }],
              },
            },
          };
        }
        if (req.path === "/rest/api/2/issue/LEL-101") {
          return {
            payload: {
              key: "LEL-101",
              id: "101",
              fields: {
                project: { id: "10848", key: "LEL" },
                issuetype: { id: "10101", name: "Sub-task" },
                parent: { key: "LEL-42", id: "42" },
                summary: "Existing",
              },
            },
          };
        }
        if (req.path === "/rest/api/2/issue/LEL-1") {
          return {
            payload: {
              key: "LEL-1",
              fields: { status: { id: "5", name: "Done" } },
            },
          };
        }
        if (req.path.endsWith("details.json"))
          return { payload: { key: "LEL-1", id: 1 } };
        if (req.path.endsWith("transitions.json"))
          return { payload: { transitions: [] } };
        if (req.path.endsWith("allData.json")) {
          return {
            payload: {
              rapidViewId: 298290,
              columnsData: {
                columns: [{ id: 3, name: "Done", statusIds: ["5"] }],
              },
              issuesData: { issues: [] },
            },
          };
        }
        throw new Error(`unexpected ${req.path}`);
      },
    };

    const batchNoop = await store.planBatch("batch-noop", transport, {
      parent: "LEL-42",
      items: [{ summary: "Existing", normalized: "Existing" }],
    });
    assert.equal(batchNoop.state, "Completed");
    assert.equal(batchNoop.writes, 0);
    assert.equal((await store.status("batch-noop")).state, "Completed");
    assert.equal(
      (
        await store.resume("batch-noop", () => {
          throw new Error("must not call");
        })
      ).state,
      "Completed"
    );

    const targetNoop = await store.planTarget("target-noop", transport, {
      issueKey: "LEL-1",
      status: "5",
    });
    assert.equal(targetNoop.state, "Completed");
    assert.equal(targetNoop.alreadyInStatus, true);
    assert.equal((await store.status("target-noop")).state, "Completed");
    assert.equal(
      (
        await store.resume("target-noop", () => {
          throw new Error("must not call");
        })
      ).state,
      "Completed"
    );
    const competingPlans = await Promise.allSettled([
      store.planTarget("contested", transport, {
        issueKey: "LEL-1",
        status: "5",
      }),
      store.planComment("contested", {
        issueKey: "LEL-1",
        fragments: [{ type: "text", text: "Example" }],
      }),
    ]);
    const accepted = competingPlans.filter(
      ({ status }) => status === "fulfilled"
    );
    assert.equal(accepted.length, 1);
    assert.equal(
      (await store.status("contested")).state,
      accepted[0].value.state
    );
    assert.equal(writes, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
