import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  discoverEditMeta,
  editStateHash,
  planEdit,
} from "../../scripts/jira_protocol/operations-edit.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

const CHECKLIST = "customfield_10111";

function makeFixture({
  description = "Old description",
  checklist = null,
  writable = true,
  applyWrite = true,
  loseResponse = false,
} = {}) {
  const state = {
    description,
    [CHECKLIST]: checklist,
    status: { id: "1", name: "Open" },
    parent: { key: "LEL-9" },
  };
  const meta = {
    description: {
      name: "Description",
      required: false,
      schema: { type: "string", system: "description" },
      operations: writable ? ["set"] : [],
    },
    [CHECKLIST]: {
      name: "Checklist",
      required: false,
      schema: { type: "array", items: "string" },
      operations: writable ? ["add", "set", "remove"] : [],
    },
  };
  let writes = 0;
  let lastWrite = null;
  const transport = {
    get writes() {
      return writes;
    },
    get state() {
      return state;
    },
    get lastWrite() {
      return lastWrite;
    },
    async request({ method = "GET", path, json }) {
      if (method === "PUT") {
        writes += 1;
        lastWrite = json;
        if (applyWrite) Object.assign(state, json.fields);
        if (loseResponse) throw new Error("response lost after dispatch");
        return { payload: null, response: { status: 204 } };
      }
      if (path.endsWith("/editmeta")) return { payload: { fields: meta } };
      if (path === "/rest/api/2/issue/LEL-1")
        return { payload: { key: "LEL-1", fields: state } };
      throw new Error(`unexpected request ${method} ${path}`);
    },
  };
  return transport;
}

function hashFor(transport, fields = []) {
  const checklist = {};
  for (const field of fields) checklist[field] = transport.state[field] ?? null;
  return editStateHash({
    description: transport.state.description,
    checklist,
  });
}

test("edit-meta discovers writable evidence and a matching current hash", async () => {
  const transport = makeFixture({ checklist: ["one"] });
  const result = await discoverEditMeta(transport, {
    issueKey: "LEL-1",
    checklistFields: [CHECKLIST],
  });
  assert.equal(result.ok, true);
  assert.equal(result.command, "edit-meta");
  assert.equal(result.key, "LEL-1");
  assert.equal(result.currentHash, hashFor(transport, [CHECKLIST]));
  assert.equal(result.current.statusId, "1");
  assert.equal(result.current.parentKey, "LEL-9");
  assert.equal(result.writable.description, true);
  assert.equal(result.writable.checklist[CHECKLIST], true);
  assert.deepEqual(result.fields.description.operations, ["set"]);
});

test("edit plans only against the expected old hash", async () => {
  const transport = makeFixture();
  const stale = await planEdit(transport, {
    issueKey: "LEL-1",
    description: "New description",
    expectedHash: "0".repeat(64),
  });
  assert.equal(stale.state, "Stale");
  assert.match(stale.message, /expected hash/);
  assert.equal(transport.writes, 0);

  const plan = await planEdit(transport, {
    issueKey: "LEL-1",
    description: "New description",
    expectedHash: hashFor(transport),
  });
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(plan.operation.changes.description, "New description");
  assert.match(plan.confirmation, /^[0-9a-f]{64}$/);
  assert.equal(transport.writes, 0);
});

test("edit refuses fields without writable editmeta evidence", async () => {
  const transport = makeFixture({ writable: false });
  const plan = await planEdit(transport, {
    issueKey: "LEL-1",
    description: "New description",
    expectedHash: hashFor(transport),
  });
  assert.equal(plan.state, "Stale");
  assert.match(plan.message, /not report writable/);
  assert.equal(transport.writes, 0);
});

test("edit confirm dispatches once and verifies exact readback", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-edit-"));
  try {
    const transport = makeFixture({ checklist: ["one", "two"] });
    const store = operationStore(dir);
    const plan = await store.planEdit("edit1", transport, {
      issueKey: "LEL-1",
      description: "Replaced",
      clearChecklist: [CHECKLIST],
      expectedHash: hashFor(transport, [CHECKLIST]),
    });
    assert.equal(plan.state, "AwaitingConfirmation");
    assert.equal((await store.status("edit1")).state, "AwaitingConfirmation");

    const completed = await store.confirm(
      "edit1",
      plan.confirmation,
      transport
    );
    assert.equal(completed.state, "Completed");
    assert.equal(transport.writes, 1);
    assert.deepEqual(transport.lastWrite, {
      fields: { description: "Replaced", [CHECKLIST]: null },
    });
    assert.equal(transport.state.description, "Replaced");
    assert.equal(transport.state[CHECKLIST], null);
    assert.equal(completed.readback.description, "Replaced");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("edit readback mismatch stays unknown and resume never replays", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-edit-unknown-"));
  try {
    const transport = makeFixture({ applyWrite: false, loseResponse: true });
    const store = operationStore(dir);
    const plan = await store.planEdit("edit2", transport, {
      issueKey: "LEL-1",
      description: "Replaced",
      expectedHash: hashFor(transport),
    });
    const unknown = await store.confirm(
      "edit2",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(transport.writes, 1);

    const resumed = await store.resume("edit2", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.equal(resumed.observation.targetHash, plan.targetHash);
    assert.equal(transport.writes, 1);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("edit resume reconciles a lost response from the exact target hash only", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-edit-resume-"));
  try {
    const transport = makeFixture({ checklist: ["one"], loseResponse: true });
    const store = operationStore(dir);
    const plan = await store.planEdit("edit3", transport, {
      issueKey: "LEL-1",
      description: "Replaced",
      clearChecklist: [CHECKLIST],
      expectedHash: hashFor(transport, [CHECKLIST]),
    });
    const unknown = await store.confirm(
      "edit3",
      plan.confirmation,
      transport
    );
    assert.equal(unknown.state, "Unknown");
    assert.equal(transport.writes, 1);
    assert.equal(transport.state.description, "Replaced");
    assert.equal(transport.state[CHECKLIST], null);

    const resumed = await store.resume("edit3", () => transport);
    assert.equal(resumed.state, "Completed");
    assert.equal(resumed.writes, 0);
    assert.equal(resumed.reconciliation.verified, true);
    assert.equal(transport.writes, 1);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("edit rejects an unchanged target and status/parent drift before dispatch", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-edit-stale-"));
  try {
    const transport = makeFixture();
    const hash = hashFor(transport);
    const noop = await planEdit(transport, {
      issueKey: "LEL-1",
      description: "Old description",
      expectedHash: hash,
    });
    assert.equal(noop.state, "Stale");
    assert.match(noop.message, /nothing to write/);

    const store = operationStore(dir);
    const plan = await store.planEdit("edit4", transport, {
      issueKey: "LEL-1",
      description: "Replaced",
      expectedHash: hash,
    });
    assert.equal(plan.state, "AwaitingConfirmation");
    transport.state.status = { id: "5", name: "Done" };
    const stale = await store.confirm("edit4", plan.confirmation, transport);
    assert.equal(stale.state, "Stale");
    assert.equal(transport.writes, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

function runCli(args) {
  return spawnSync(process.execPath, ["scripts/t-jira.mjs", ...args], {
    encoding: "utf8",
    env: {
      ...process.env,
      T_JIRA_LOG_FILE: join(tmpdir(), "t-jira-edit-cli.jsonl"),
    },
  });
}

test("edit and edit-meta validate offline with strict options", async () => {
  const ok = runCli([
    "validate",
    "--target-command",
    "edit",
    "--op-id",
    "e1",
    "--issue",
    "LEL-1",
    "--expected-hash",
    "a".repeat(64),
    "--description",
    "Replacement",
    "--clear-checklist",
    CHECKLIST,
  ]);
  assert.equal(ok.status, 0, ok.stdout);
  const normalized = JSON.parse(ok.stdout).normalized;
  assert.equal(normalized.expectedHash, "a".repeat(64));
  assert.deepEqual(normalized.clearChecklist, [CHECKLIST]);

  const badHash = runCli([
    "validate",
    "--target-command",
    "edit",
    "--op-id",
    "e2",
    "--issue",
    "LEL-1",
    "--expected-hash",
    "not-a-hash",
    "--description",
    "x",
  ]);
  assert.equal(badHash.status, 2);
  assert.equal(JSON.parse(badHash.stdout).error.code, "INVALID_REQUEST");

  const meta = runCli([
    "validate",
    "--target-command",
    "edit-meta",
    "--issue",
    "LEL-1",
    "--checklist-field",
    CHECKLIST,
  ]);
  assert.equal(meta.status, 0, meta.stdout);
  assert.deepEqual(JSON.parse(meta.stdout).normalized.checklistFields, [
    CHECKLIST,
  ]);

  const both = runCli([
    "validate",
    "--target-command",
    "edit",
    "--op-id",
    "e3",
    "--issue",
    "LEL-1",
    "--expected-hash",
    "a".repeat(64),
    "--description",
    "x",
    "--description-file",
    join(tmpdir(), "missing-description.txt"),
  ]);
  assert.equal(both.status, 2);
  assert.equal(JSON.parse(both.stdout).error.code, "INVALID_REQUEST");
});
