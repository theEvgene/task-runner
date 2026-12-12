import { createHash } from "node:crypto";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  canonicalJson,
  confirmationDigest,
} from "./protocol.mjs";
import {
  assertIssueKey,
  getIssueState,
} from "./operations-shared.mjs";

const HASH_PATTERN = /^[0-9a-f]{64}$/i;
const CHECKLIST_FIELD = /^customfield_\d+$/;
const EDITMETA_FIELD = /^(?:[a-z][a-z0-9_]*|customfield_\d+)$/i;
const GUARD_FIELDS = ["status", "parent"];

function assertExpectedHash(value) {
  const hash = String(value ?? "").trim().toLowerCase();
  if (!HASH_PATTERN.test(hash))
    throw new JiraProtocolError(
      "--expected-hash must be a 64-character SHA-256 hex digest"
    );
  return hash;
}

function normalizeChecklistFields(values = []) {
  const fields = [];
  for (const raw of values) {
    const field = String(raw ?? "").trim();
    if (!CHECKLIST_FIELD.test(field))
      throw new JiraProtocolError(
        "checklist fields must be customfield_<digits>"
      );
    if (!fields.includes(field)) fields.push(field);
  }
  return fields;
}

function normalizeReportFields(values = []) {
  const fields = [];
  for (const raw of values) {
    const field = String(raw ?? "").trim();
    if (!EDITMETA_FIELD.test(field))
      throw new JiraProtocolError(
        "edit-meta fields must be field ids such as description or customfield_<digits>"
      );
    if (!fields.includes(field)) fields.push(field);
  }
  return fields;
}

export function editStateHash({ description, checklist }) {
  return createHash("sha256")
    .update(
      canonicalJson({
        description: description ?? null,
        checklist: checklist ?? {},
      })
    )
    .digest("hex");
}

function checklistValues(fields, checklistFields) {
  const values = {};
  for (const field of checklistFields) values[field] = fields[field] ?? null;
  return values;
}

function emptyChecklistValue(value) {
  if (value === null || value === undefined) return true;
  if (typeof value === "string") return value.trim() === "";
  if (Array.isArray(value)) return value.length === 0;
  if (typeof value === "object") return Object.keys(value).length === 0;
  return false;
}

function writable(meta) {
  return (
    meta &&
    typeof meta === "object" &&
    Array.isArray(meta.operations) &&
    meta.operations.map(String).includes("set")
  );
}

function fieldEvidence(meta) {
  if (!meta || typeof meta !== "object")
    return { present: false, writable: false, operations: [] };
  return {
    present: true,
    name: typeof meta.name === "string" ? meta.name : null,
    required: meta.required === true,
    writable: writable(meta),
    operations: Array.isArray(meta.operations)
      ? meta.operations.map(String)
      : [],
    ...(meta.schema && typeof meta.schema === "object"
      ? { schema: meta.schema }
      : {}),
  };
}

function readFields(checklistFields) {
  return ["description", ...GUARD_FIELDS, ...checklistFields];
}

async function getIssueEditMeta(transport, issueKey) {
  const { payload } = await transport.request({
    path: `/rest/api/2/issue/${issueKey}/editmeta`,
  });
  if (
    !payload ||
    typeof payload !== "object" ||
    !payload.fields ||
    typeof payload.fields !== "object" ||
    Array.isArray(payload.fields)
  )
    throw new JiraProtocolError(
      "issue editmeta did not contain a supported fields object"
    );
  return payload.fields;
}

function guardFor(state) {
  const statusId = state.fields.status?.id;
  return {
    statusId:
      statusId === undefined || statusId === null ? null : String(statusId),
    parentKey: state.fields.parent?.key ?? null,
  };
}

function guardMatches(current, expected) {
  if (!expected) return true;
  return (
    (current.statusId ?? null) === (expected.statusId ?? null) &&
    (current.parentKey ?? null) === (expected.parentKey ?? null)
  );
}

function readbackChecklist(fields, checklistFields) {
  return checklistValues(fields, checklistFields);
}

export async function discoverEditMeta(
  transport,
  { issueKey, reportFields = [], checklistFields = [] }
) {
  const key = assertIssueKey(issueKey);
  const checklist = normalizeChecklistFields(checklistFields);
  const requested = normalizeReportFields(reportFields);
  const [state, meta] = await Promise.all([
    getIssueState(transport, key, readFields(checklist)),
    getIssueEditMeta(transport, key),
  ]);
  const reported = ["description", ...requested, ...checklist];
  const fields = {};
  for (const field of reported) fields[field] = fieldEvidence(meta[field]);
  const currentChecklist = checklistValues(state.fields, checklist);
  return {
    ok: true,
    command: "edit-meta",
    key,
    currentHash: editStateHash({
      description: state.fields.description ?? null,
      checklist: currentChecklist,
    }),
    current: {
      description: state.fields.description ?? null,
      checklist: currentChecklist,
      ...guardFor(state),
    },
    fields,
    writable: {
      description: fields.description.writable === true,
      checklist: Object.fromEntries(
        checklist.map((field) => [field, fields[field].writable === true])
      ),
    },
  };
}

export async function planEdit(
  transport,
  {
    issueKey,
    description,
    clearChecklist = [],
    expectedHash,
    expectedGuard = null,
  }
) {
  const key = assertIssueKey(issueKey);
  const hash = assertExpectedHash(expectedHash);
  const checklist = normalizeChecklistFields(clearChecklist);
  if (description === undefined && checklist.length === 0)
    throw new JiraProtocolError(
      "edit requires --description, --description-file, or --clear-checklist"
    );
  if (description !== undefined && typeof description !== "string")
    throw new JiraProtocolError("description replacement must be text");

  const [state, meta] = await Promise.all([
    getIssueState(transport, key, readFields(checklist)),
    getIssueEditMeta(transport, key),
  ]);
  const currentGuard = guardFor(state);
  const currentChecklist = checklistValues(state.fields, checklist);
  const currentHash = editStateHash({
    description: state.fields.description ?? null,
    checklist: currentChecklist,
  });

  // A caller-provided old hash binds the plan to the exact content it
  // observed. Any change since then is stale before a write is attempted.
  if (currentHash !== hash)
    return {
      state: "Stale",
      message:
        "Issue description or checklist changed since the expected hash; create a new operation",
      expectedHash: hash,
      currentHash,
      current: { ...currentGuard, description: state.fields.description ?? null },
    };

  // Only fields the instance's editmeta marks as `set`-writable are edited.
  const refusal = [];
  if (description !== undefined && !writable(meta.description))
    refusal.push("description");
  for (const field of checklist) {
    if (!writable(meta[field])) refusal.push(field);
  }
  if (refusal.length)
    return {
      state: "Stale",
      message: `editmeta does not report writable fields: ${refusal.join(", ")}`,
      expectedHash: hash,
      currentHash,
      fields: Object.fromEntries(
        refusal.map((field) => [field, fieldEvidence(meta[field])])
      ),
    };

  if (!guardMatches(currentGuard, expectedGuard))
    return {
      state: "Stale",
      message: "Issue status or parent changed since planning; create a new operation",
      expectedHash: hash,
      currentHash,
      current: currentGuard,
    };

  const changes = {};
  if (description !== undefined) changes.description = description;
  for (const field of checklist) changes[field] = null;
  const targetChecklist = {};
  for (const field of checklist) targetChecklist[field] = null;
  const targetHash = editStateHash({
    description:
      description !== undefined
        ? description
        : (state.fields.description ?? null),
    checklist:
      checklist.length === 0
        ? currentChecklist
        : {
            ...currentChecklist,
            ...targetChecklist,
          },
  });
  if (targetHash === currentHash)
    return {
      state: "Stale",
      message:
        "Edit target already equals the current description and checklist; nothing to write",
      expectedHash: hash,
      currentHash,
      targetHash,
    };

  const operation = {
    kind: "edit",
    issueKey: key,
    expectedHash: hash,
    changes: {
      ...(description !== undefined ? { description } : {}),
      ...(checklist.length ? { clearChecklist: checklist } : {}),
    },
  };
  return {
    state: "AwaitingConfirmation",
    operation,
    confirmation: confirmationDigest(operation),
    targetHash,
    expectedHash: hash,
    currentHash,
    current: {
      ...currentGuard,
      description: state.fields.description ?? null,
      checklist: currentChecklist,
    },
    fields: Object.fromEntries(
      Object.keys(changes).map((field) => [field, fieldEvidence(meta[field])])
    ),
  };
}

export async function editIssue(transport, input) {
  const plan = await planEdit(transport, input);
  if (plan.state !== "AwaitingConfirmation") return plan;
  if (!guardMatches(plan.current, input.expectedGuard))
    return {
      ...plan,
      state: "Stale",
      message:
        "Issue status or parent changed since planning; create a new operation",
    };
  if (input.confirm !== plan.confirmation)
    return { state: "AwaitingConfirmation", ...plan };
  const changes = plan.operation.changes;
  const checklist = changes.clearChecklist ?? [];
  const fields = {};
  if (changes.description !== undefined)
    fields.description = changes.description;
  for (const field of checklist) fields[field] = null;
  await transport.request({
    method: "PUT",
    path: `/rest/api/2/issue/${plan.operation.issueKey}`,
    json: { fields },
    expect: "text",
    mutation: true,
  });
  let readback;
  try {
    readback = await getIssueState(
      transport,
      plan.operation.issueKey,
      readFields(checklist)
    );
  } catch (error) {
    throw new JiraAmbiguousOutcome("edit readback failed", { cause: error });
  }
  const observedChecklist = readbackChecklist(readback.fields, checklist);
  if (
    changes.description !== undefined &&
    readback.fields.description !== changes.description
  )
    throw new JiraAmbiguousOutcome(
      "edit response could not be confirmed by exact description readback"
    );
  const unclear = checklist.filter(
    (field) => !emptyChecklistValue(observedChecklist[field])
  );
  if (unclear.length)
    throw new JiraAmbiguousOutcome(
      `edit response could not be confirmed by checklist readback: ${unclear.join(", ")}`
    );
  return {
    ...plan,
    state: "Completed",
    readback: {
      description: readback.fields.description ?? null,
      checklist: observedChecklist,
    },
  };
}
