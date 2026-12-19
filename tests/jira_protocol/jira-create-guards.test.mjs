import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
} from "../../scripts/jira_protocol/protocol.mjs";
import {
  prohibitedCreateFieldReason,
  assertAllowedCreateFields,
} from "../../scripts/jira_protocol/create-guards.mjs";
import {
  createSubtask,
  verifyCreatedSubtask,
} from "../../scripts/jira_protocol/operations-subtask.mjs";
import {
  createEpic,
  verifyCreatedEpic,
} from "../../scripts/jira_protocol/operations-epic.mjs";
import { parseBatchFile } from "../../scripts/jira_protocol/batch-parse.mjs";
import { planSubtaskBatch } from "../../scripts/jira_protocol/batch-plan.mjs";

test("creation guards classify checklist and engineering-hour field ids and metadata", () => {
  assert.equal(prohibitedCreateFieldReason("summary"), null);
  assert.equal(prohibitedCreateFieldReason("description"), null);
  assert.equal(prohibitedCreateFieldReason("assignee"), null);
  assert.equal(
    prohibitedCreateFieldReason("customfield_12345", { name: "Team" }),
    null
  );
  for (const [id, meta] of [
    ["checklist", null],
    ["customfield_12345", { name: "Checklist" }],
    ["customfield_12345", { key: "check_list" }],
    ["customfield_12345", { name: "Чек-лист" }],
  ]) {
    assert.equal(
      prohibitedCreateFieldReason(id, meta),
      "checklist fields are prohibited"
    );
  }
  for (const [id, meta] of [
    ["timeoriginalestimate", null],
    ["timeestimate", null],
    ["aggregatetimeoriginalestimate", null],
    ["engineering_hours", null],
    ["customfield_12345", { label: "Engineering hours" }],
    ["customfield_12345", { label: "Оценка трудозатрат" }],
    ["customfield_12345", { name: "Инженерные часы" }],
    [
      "customfield_12345",
      { schema: { custom: "com.example:engineering-effort" } },
    ],
  ]) {
    assert.equal(
      prohibitedCreateFieldReason(id, meta),
      "engineering-hour estimate fields are prohibited"
    );
  }
  assert.throws(
    () =>
      assertAllowedCreateFields(
        { customfield_12345: "yes" },
        {
          metadata: { customfield_12345: { name: "Checklist" } },
          context: "subtask creation payload",
        }
      ),
    /subtask creation payload: field 'customfield_12345' \(Checklist\) is prohibited: checklist fields are prohibited/
  );
});

function subtaskFixture({ metaFields = {}, readbackAssignee } = {}) {
  const calls = [];
  let created = null;
  const transport = {
    origin: "https://jira3.tcsbank.ru",
    async request(request) {
      calls.push(request);
      if (request.path === "/rest/api/2/issue/createmeta") {
        return {
          payload: {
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
                      project: { name: "Project", required: false },
                      issuetype: { name: "Issue Type", required: false },
                      description: { name: "Description", required: false },
                      ...metaFields,
                    },
                  },
                ],
              },
            ],
          },
        };
      }
      if (request.path === "/rest/api/2/issue/LEL-42")
        return {
          payload: {
            key: "LEL-42",
            id: "42",
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
            },
          },
        };
      if (request.method === "POST" && request.path === "/rest/api/2/issue") {
        created = structuredClone(request.json?.fields ?? {});
        return {
          payload: { key: "LEL-99", id: "99" },
          response: { status: 201 },
        };
      }
      if (request.path === "/rest/api/2/issue/LEL-99") {
        const assigneeName =
          readbackAssignee !== undefined
            ? readbackAssignee
            : typeof created?.assignee === "string"
              ? created.assignee
              : null;
        return {
          payload: {
            key: "LEL-99",
            id: "99",
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10101", name: "Sub-task" },
              parent: { key: "LEL-42", id: "42" },
              summary: created?.summary,
              description: created?.description,
              assignee: assigneeName ? { name: assigneeName } : null,
            },
          },
        };
      }
      throw new Error(
        `unexpected request ${request.method ?? "GET"} ${request.path}`
      );
    },
  };
  return { transport, calls };
}

test("single subtask creation rejects prohibited offline and metadata fields before POST", async () => {
  const offline = subtaskFixture();
  await assert.rejects(
    createSubtask(offline.transport, {
      parent: "LEL-42",
      summary: "Offline guard",
      fields: { timeoriginalestimate: "4" },
    }),
    /engineering-hour estimate fields are prohibited/
  );
  assert.equal(offline.calls.length, 0);

  for (const [metaName, pattern] of [
    ["Checklist", /checklist fields are prohibited/],
    ["Engineering hours", /engineering-hour estimate fields are prohibited/],
  ]) {
    const fixture = subtaskFixture({
      metaFields: {
        customfield_77777: { name: metaName, required: false },
      },
    });
    await assert.rejects(
      createSubtask(fixture.transport, {
        parent: "LEL-42",
        summary: "Metadata guard",
        fields: { customfield_77777: "yes" },
      }),
      pattern
    );
    assert.equal(
      fixture.calls.some((call) => call.method === "POST"),
      false
    );
  }
});

test("single subtask creation verifies the actual assignee readback", async () => {
  const fixture = subtaskFixture({
    metaFields: { assignee: { name: "Assignee", required: false } },
  });
  const input = {
    parent: "LEL-42",
    summary: "Assigned subtask",
    fields: { assignee: "target.user" },
  };
  const preview = await createSubtask(fixture.transport, input);
  assert.equal(preview.state, "AwaitingConfirmation");
  const done = await createSubtask(fixture.transport, {
    ...input,
    confirm: preview.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.readback.assignee, "target.user");
  assert.equal(done.readback.assigneeMatched, true);

  const mismatch = subtaskFixture({
    metaFields: { assignee: { name: "Assignee", required: false } },
    readbackAssignee: "other.user",
  });
  const mismatchPreview = await createSubtask(mismatch.transport, input);
  await assert.rejects(
    createSubtask(mismatch.transport, {
      ...input,
      confirm: mismatchPreview.confirmation,
    }),
    (error) => {
      assert.ok(error instanceof JiraAmbiguousOutcome);
      assert.equal(error.issueKey, "LEL-99");
      assert.equal(error.verification.assigneeMatched, false);
      return true;
    }
  );
});

test("verifyCreatedSubtask and verifyCreatedEpic report and enforce assignee readback", async () => {
  const subtaskTransport = (assignee) => ({
    origin: "https://jira3.tcsbank.ru",
    async request(request) {
      if (request.path !== "/rest/api/2/issue/LEL-99")
        throw new JiraProtocolError("unexpected request");
      return {
        payload: {
          key: "LEL-99",
          id: "99",
          fields: {
            project: { id: "10848", key: "LEL" },
            issuetype: { id: "10101", name: "Sub-task" },
            parent: { key: "LEL-42", id: "42" },
            summary: "Subtask",
            assignee: assignee ? { name: assignee } : null,
          },
        },
      };
    },
  });
  const subtaskFields = { summary: "Subtask", assignee: "target.user" };
  const subtaskDone = await verifyCreatedSubtask(
    subtaskTransport("target.user"),
    "LEL-99",
    "LEL-42",
    { id: "10101" },
    subtaskFields
  );
  assert.equal(subtaskDone.readback.assignee, "target.user");
  assert.equal(subtaskDone.readback.assigneeMatched, true);
  await assert.rejects(
    verifyCreatedSubtask(
      subtaskTransport("other.user"),
      "LEL-99",
      "LEL-42",
      { id: "10101" },
      subtaskFields
    ),
    (error) =>
      error instanceof JiraAmbiguousOutcome &&
      error.verification.assigneeMatched === false
  );

  const epicTransport = (assignee) => ({
    origin: "https://jira3.tcsbank.ru",
    async request(request) {
      if (request.path === "/rest/api/2/issue/LEL-43")
        return {
          payload: {
            key: "LEL-43",
            id: "43",
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10000", name: "Epic" },
              summary: "Epic",
              customfield_10104: "Epic",
              assignee: assignee ? { name: assignee } : null,
            },
          },
        };
      if (request.path === "/rest/greenhopper/1.0/issue/matchesBoard")
        return {
          payload: { issueIdsOrKeys: ["LEL-43"], issuesInBacklog: ["LEL-43"] },
        };
      throw new JiraProtocolError("unexpected request");
    },
  });
  const epicFields = {
    summary: "Epic",
    customfield_10104: "Epic",
    assignee: "target.user",
  };
  const epicDone = await verifyCreatedEpic(
    epicTransport("target.user"),
    "LEL-43",
    epicFields,
    { requireBacklog: true }
  );
  assert.equal(epicDone.readback.assignee, "target.user");
  assert.equal(epicDone.readback.assigneeMatched, true);
  await assert.rejects(
    verifyCreatedEpic(epicTransport("other.user"), "LEL-43", epicFields, {
      requireBacklog: true,
    }),
    (error) =>
      error instanceof JiraAmbiguousOutcome &&
      error.verification.assigneeMatched === false
  );
});

function epicGuardFixture(extraFields = []) {
  const calls = [];
  const transport = {
    origin: "https://jira3.tcsbank.ru",
    atlToken: "fixture-token",
    async request(request) {
      calls.push(request);
      if (request.path === "/secure/QuickCreateIssue!default.jspa") {
        return {
          payload: {
            atl_token: "model-csrf-token",
            formToken: "opaque-form-token",
            fields: [
              {
                id: "project",
                label: "Project",
                required: true,
                editHtml: '<input name="pid" value="10848">',
              },
              {
                id: "issuetype",
                label: "Issue type",
                required: true,
                editHtml: '<input name="issuetype" value="10000">',
              },
              {
                id: "summary",
                label: "Summary",
                required: true,
                editHtml: '<input name="summary" value="">',
              },
              {
                id: "customfield_10104",
                label: "Epic Name",
                required: true,
                editHtml: '<input name="customfield_10104" value="">',
              },
              ...extraFields,
            ],
          },
        };
      }
      if (request.path === "/secure/QuickCreateIssue.jspa")
        return { payload: { issueKey: "LEL-43" } };
      throw new Error(`unexpected ${request.path}`);
    },
  };
  return { transport, calls };
}

test("backlog issue creation rejects prohibited offline and model fields before submit", async () => {
  const offline = epicGuardFixture();
  await assert.rejects(
    createEpic(offline.transport, {
      summary: "Guarded Epic",
      fields: { checklist: "a" },
    }),
    /checklist fields are prohibited/
  );
  assert.equal(offline.calls.length, 0);

  const fixture = epicGuardFixture([
    {
      id: "customfield_77777",
      label: "Checklist",
      required: false,
      editHtml: '<input name="customfield_77777">',
    },
  ]);
  await assert.rejects(
    createEpic(fixture.transport, {
      summary: "Guarded Epic",
      fields: { customfield_77777: "a" },
    }),
    /checklist fields are prohibited/
  );
  assert.equal(
    fixture.calls.some(
      (call) =>
        call.method === "POST" && call.path === "/secure/QuickCreateIssue.jspa"
    ),
    false
  );
});

test("batch parsing and live metadata planning reject prohibited fields before any write", async () => {
  assert.throws(
    () =>
      parseBatchFile(
        JSON.stringify([{ summary: "One", fields: { checklist: "a" } }])
      ),
    /batch item 1: field checklist is prohibited: checklist fields are prohibited/
  );
  assert.throws(
    () =>
      parseBatchFile(
        JSON.stringify([
          { summary: "One", fields: { timeoriginalestimate: "2" } },
        ])
      ),
    /engineering-hour estimate fields are prohibited/
  );

  const calls = [];
  const transport = {
    origin: "https://jira3.tcsbank.ru",
    async request(request) {
      calls.push(request);
      if (request.path === "/rest/api/2/issue/createmeta") {
        return {
          payload: {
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
                      project: { name: "Project", required: false },
                      issuetype: { name: "Issue Type", required: false },
                      customfield_55555: {
                        name: "Checklist",
                        required: false,
                      },
                    },
                  },
                ],
              },
            ],
          },
        };
      }
      if (request.path === "/rest/api/2/issue/LEL-42")
        return {
          payload: {
            key: "LEL-42",
            id: "42",
            fields: {
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
              subtasks: [],
            },
          },
        };
      throw new Error(`unexpected ${request.path}`);
    },
  };
  await assert.rejects(
    planSubtaskBatch(transport, {
      parent: "LEL-42",
      items: [
        {
          summary: "One",
          normalized: "One",
          fields: { customfield_55555: "yes" },
        },
      ],
    }),
    /batch item 1 creation payload: field 'customfield_55555' \(Checklist\) is prohibited: checklist fields are prohibited/
  );
  assert.equal(
    calls.some((call) => call.method === "POST"),
    false
  );
});

test("CLI validate rejects prohibited single and batch creation fields with exit 2", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "jira-create-guards-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = {
    ...process.env,
    JIRA_SESSION_COOKIE: "",
    T_JIRA_STATE_DIR: join(dir, "state"),
    T_JIRA_CHUNK_DIR: join(dir, "chunks"),
    T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
  };
  const run = (args) => {
    const res = spawnSync(process.execPath, ["scripts/t-jira.mjs", ...args], {
      encoding: "utf8",
      env,
    });
    let body = null;
    try {
      body = JSON.parse(res.stdout);
    } catch {}
    return { status: res.status, body };
  };

  const single = run([
    "validate",
    "--target-command",
    "create-subtask",
    "--op-id",
    "guard-single",
    "--parent",
    "LEL-42",
    "--summary",
    "One",
    "--fields",
    '{"checklist":"a"}',
  ]);
  assert.equal(single.status, 2);
  assert.equal(single.body.error.code, "INVALID_REQUEST");
  assert.match(single.body.error.message, /prohibited/);

  const batchPath = join(dir, "batch.json");
  writeFileSync(
    batchPath,
    JSON.stringify([{ summary: "One", fields: { timeoriginalestimate: "2" } }])
  );
  const batch = run([
    "validate",
    "--target-command",
    "create-subtask",
    "--op-id",
    "guard-batch",
    "--parent",
    "LEL-42",
    "--file",
    batchPath,
  ]);
  assert.equal(batch.status, 2);
  assert.equal(batch.body.error.code, "INVALID_REQUEST");
  assert.match(batch.body.error.message, /prohibited/);

  const epic = run([
    "validate",
    "--target-command",
    "create-backlog-issue",
    "--op-id",
    "guard-epic",
    "--summary",
    "Epic",
    "--fields",
    '{"engineering_hours":"3"}',
  ]);
  assert.equal(epic.status, 2);
  assert.equal(epic.body.error.code, "INVALID_REQUEST");
  assert.match(epic.body.error.message, /engineering-hour/);

  const allowed = run([
    "validate",
    "--target-command",
    "create-subtask",
    "--op-id",
    "guard-allowed",
    "--parent",
    "LEL-42",
    "--summary",
    "One",
    "--fields",
    '{"Team":"SERVICE"}',
  ]);
  assert.equal(allowed.status, 0);
  assert.deepEqual(allowed.body.normalized.fieldKeys, ["Team"]);
});
