import { createHash } from "node:crypto";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  canonicalJson,
  confirmationDigest,
} from "./protocol.mjs";
import { assertIssueKey, getIssueState } from "./operations-shared.mjs";

const HASH_PATTERN = /^[0-9a-f]{64}$/i;
const CHECKLIST_FIELD = /^customfield_\d+$/;
const EDITMETA_FIELD = /^(?:[a-z][a-z0-9_]*|customfield_\d+)$/i;
const GUARD_FIELDS = ["status", "parent"];
const OPERATION_KEYS = [
  "changes",
  "expectedHash",
  "guard",
  "issueKey",
  "kind",
  "targetHash",
].sort();
const CHANGE_KEYS = ["clearChecklist", "description"];

function assertExpectedHash(value) {
  const hash = String(value ?? "")
    .trim()
    .toLowerCase();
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

function hasOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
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

// Labels also use string arrays. Require checklist identity and exclude
// text projections and required fields before offering a clear.
function checklistCandidate(meta) {
  const schema = meta?.schema;
  if (!schema || typeof schema !== "object" || Array.isArray(schema))
    return false;
  if (meta.required || !/^checklist$/i.test(meta.name?.trim?.() ?? ""))
    return false;
  return (
    schema.type === "array" &&
    schema.items === "string" &&
    (!schema.custom || /checklist/i.test(schema.custom))
  );
}

function isChecklistCandidate(field, meta) {
  return CHECKLIST_FIELD.test(field) && checklistCandidate(meta);
}

export function checklistCandidates(metaFields) {
  return Object.keys(metaFields)
    .filter((field) => isChecklistCandidate(field, metaFields[field]))
    .sort()
    .map((field) => ({ field, ...fieldEvidence(metaFields[field]) }));
}

function readFields(checklistFields) {
  return ["description", ...GUARD_FIELDS, ...checklistFields];
}

function currentDescription(fields) {
  if (!hasOwn(fields, "description"))
    throw new JiraProtocolError("issue read did not include description");
  const value = fields.description ?? null;
  if (value !== null && typeof value !== "string")
    throw new JiraProtocolError("issue description has an unsupported shape");
  return value;
}

function checklistValue(fields, field, ErrorType, message) {
  if (!hasOwn(fields, field))
    throw new ErrorType(`${message} did not include ${field}`);
  const value = fields[field] ?? null;
  if (
    value !== null &&
    (!Array.isArray(value) || !value.every((item) => typeof item === "string"))
  )
    throw new ErrorType(`${message} for ${field} has an unsupported shape`);
  // Jira may return [] after a successful clear submitted as null.
  return value?.length === 0 ? null : value;
}

function currentChecklist(fields, checklistFields) {
  const values = {};
  for (const field of checklistFields)
    values[field] = checklistValue(
      fields,
      field,
      JiraProtocolError,
      "issue read"
    );
  return values;
}

function readbackChecklist(fields, checklistFields) {
  const values = {};
  for (const field of checklistFields)
    values[field] = checklistValue(
      fields,
      field,
      JiraAmbiguousOutcome,
      "edit readback"
    );
  return values;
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
  const status = state.fields.status;
  if (
    status !== undefined &&
    status !== null &&
    (typeof status !== "object" || Array.isArray(status))
  )
    throw new JiraProtocolError("issue status has an unsupported shape");
  const parent = state.fields.parent;
  if (
    parent !== undefined &&
    parent !== null &&
    (typeof parent !== "object" || Array.isArray(parent))
  )
    throw new JiraProtocolError("issue parent has an unsupported shape");
  const statusId = status?.id;
  if (!/^[1-9]\d*$/.test(String(statusId)) || (parent != null && !parent.key))
    throw new JiraProtocolError("issue status or parent is incomplete");
  return {
    statusId:
      statusId === undefined || statusId === null ? null : String(statusId),
    parentKey: parent?.key ?? null,
  };
}

export function editGuardMatches(current, expected) {
  if (!expected) return true;
  return (
    (current.statusId ?? null) === (expected.statusId ?? null) &&
    (current.parentKey ?? null) === (expected.parentKey ?? null)
  );
}

export function assertEditOperationShape(operation) {
  if (
    !operation ||
    typeof operation !== "object" ||
    Array.isArray(operation) ||
    operation.kind !== "edit"
  )
    throw new JiraProtocolError("edit plan is not a supported edit operation");
  const keys = Object.keys(operation).sort();
  if (
    keys.length !== OPERATION_KEYS.length ||
    keys.some((key, index) => key !== OPERATION_KEYS[index])
  )
    throw new JiraProtocolError(
      "edit plan contains unsupported operation fields"
    );
  assertIssueKey(operation.issueKey);
  assertExpectedHash(operation.expectedHash);
  assertExpectedHash(operation.targetHash);
  if (operation.targetHash === operation.expectedHash)
    throw new JiraProtocolError("edit target matches the original hash");
  const guard = operation.guard;
  if (!guard || typeof guard !== "object" || Array.isArray(guard))
    throw new JiraProtocolError("edit plan guard has an unsupported shape");
  if (
    Object.keys(guard).sort().join(",") !== "parentKey,statusId" ||
    !(typeof guard.statusId === "string" && /^[1-9]\d*$/.test(guard.statusId))
  )
    throw new JiraProtocolError(
      "edit plan guard status has an unsupported shape"
    );
  if (
    guard.parentKey !== null &&
    !(typeof guard.parentKey === "string" && /^LEL-\d+$/.test(guard.parentKey))
  )
    throw new JiraProtocolError(
      "edit plan guard parent has an unsupported shape"
    );
  const changes = operation.changes;
  if (!changes || typeof changes !== "object" || Array.isArray(changes))
    throw new JiraProtocolError("edit plan changes have an unsupported shape");
  for (const key of Object.keys(changes))
    if (!CHANGE_KEYS.includes(key))
      throw new JiraProtocolError(
        `edit plan contains an unsupported change: ${key}`
      );
  if (Object.keys(changes).length === 0)
    throw new JiraProtocolError("edit plan contains no supported change");
  if (
    changes.description !== undefined &&
    typeof changes.description !== "string"
  )
    throw new JiraProtocolError(
      "edit plan description has an unsupported shape"
    );
  if (changes.clearChecklist !== undefined) {
    if (
      !Array.isArray(changes.clearChecklist) ||
      !changes.clearChecklist.length
    )
      throw new JiraProtocolError("edit requires a nonempty checklist array");
    const clear = normalizeChecklistFields(changes.clearChecklist);
    if (clear.length !== changes.clearChecklist.length)
      throw new JiraProtocolError("edit plan repeats a checklist field");
  }
  return operation;
}

export function editConfirmation(operation) {
  return confirmationDigest(assertEditOperationShape(operation));
}

export function matchesEditPlan(plan) {
  const { operation } = plan;
  return (
    editConfirmation(operation) === plan.confirmation &&
    operation.issueKey === plan.args.issueKey &&
    operation.expectedHash === plan.args.expectedHash &&
    operation.targetHash === plan.targetHash &&
    !!plan.guard &&
    editGuardMatches(plan.guard, operation.guard)
  );
}

export async function readEditState(transport, issueKey, checklistFields = []) {
  const key = assertIssueKey(issueKey);
  const checklist = normalizeChecklistFields(checklistFields);
  const state = await getIssueState(transport, key, readFields(checklist));
  const description = currentDescription(state.fields);
  const values = currentChecklist(state.fields, checklist);
  return {
    key,
    description,
    checklist: values,
    guard: guardFor(state),
    hash: editStateHash({ description, checklist: values }),
  };
}

export async function discoverEditMeta(
  transport,
  { issueKey, reportFields = [], checklistFields = [] }
) {
  const key = assertIssueKey(issueKey);
  const requested = normalizeReportFields(reportFields);
  const checklist = normalizeChecklistFields(checklistFields);
  const meta = await getIssueEditMeta(transport, key);
  for (const field of checklist)
    if (!isChecklistCandidate(field, meta[field]))
      throw new JiraProtocolError(
        `--checklist-field ${field} is not a checklist candidate in editmeta`
      );
  const state = await readEditState(transport, key, checklist);
  const reported = [...new Set(["description", ...requested, ...checklist])];
  const fields = {};
  for (const field of reported) fields[field] = fieldEvidence(meta[field]);
  return {
    ok: true,
    command: "edit-meta",
    key,
    currentHash: state.hash,
    current: {
      description: state.description,
      checklist: state.checklist,
      ...state.guard,
    },
    fields,
    checklistCandidates: checklistCandidates(meta),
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

  const meta = await getIssueEditMeta(transport, key);

  // Only checklist candidates discovered in editmeta may be cleared.
  const unrelated = checklist.filter(
    (field) => !isChecklistCandidate(field, meta[field])
  );
  if (unrelated.length)
    return {
      state: "Stale",
      message: `editmeta does not identify checklist candidates: ${unrelated.join(", ")}`,
      expectedHash: hash,
      fields: Object.fromEntries(
        unrelated.map((field) => [field, fieldEvidence(meta[field])])
      ),
    };

  const state = await readEditState(transport, key, checklist);
  // A caller-provided old hash binds the plan to the exact content it
  // observed. Any change since then is stale before a write is attempted.
  if (state.hash !== hash)
    return {
      state: "Stale",
      message:
        "Issue description or checklist changed since the expected hash; create a new operation",
      expectedHash: hash,
      currentHash: state.hash,
      current: { ...state.guard, description: state.description },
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
      currentHash: state.hash,
      fields: Object.fromEntries(
        refusal.map((field) => [field, fieldEvidence(meta[field])])
      ),
    };

  // The guard is part of the digest, so a status or parent change cannot be
  // confirmed against the digest of a different plan revision.
  if (!editGuardMatches(state.guard, expectedGuard))
    return {
      state: "Stale",
      message:
        "Issue status or parent changed since planning; create a new operation",
      expectedHash: hash,
      currentHash: state.hash,
      current: state.guard,
    };

  const changes = {};
  if (description !== undefined) changes.description = description;
  for (const field of checklist) changes[field] = null;
  const targetChecklist = {};
  for (const field of checklist) targetChecklist[field] = null;
  const targetHash = editStateHash({
    description: description !== undefined ? description : state.description,
    checklist:
      checklist.length === 0
        ? state.checklist
        : {
            ...state.checklist,
            ...targetChecklist,
          },
  });
  if (targetHash === state.hash)
    return {
      state: "Stale",
      message:
        "Edit target already equals the current description and checklist; nothing to write",
      expectedHash: hash,
      currentHash: state.hash,
      targetHash,
    };

  const operation = assertEditOperationShape({
    kind: "edit",
    issueKey: key,
    expectedHash: hash,
    targetHash,
    guard: state.guard,
    changes: {
      ...(description !== undefined ? { description } : {}),
      ...(checklist.length ? { clearChecklist: checklist } : {}),
    },
  });
  return {
    state: "AwaitingConfirmation",
    operation,
    confirmation: confirmationDigest(operation),
    targetHash,
    expectedHash: hash,
    currentHash: state.hash,
    current: {
      ...state.guard,
      description: state.description,
      checklist: state.checklist,
    },
    fields: Object.fromEntries(
      Object.keys(changes).map((field) => [field, fieldEvidence(meta[field])])
    ),
  };
}

export async function editIssue(transport, input) {
  const plan = await planEdit(transport, input);
  if (plan.state !== "AwaitingConfirmation") return plan;
  if (editConfirmation(plan.operation) !== plan.confirmation)
    return {
      ...plan,
      state: "Stale",
      message: "Edit plan does not match its confirmation digest",
    };
  if (!editGuardMatches(plan.current, input.expectedGuard))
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
  let observedDescription;
  try {
    if (!editGuardMatches(guardFor(readback), plan.operation.guard))
      throw new JiraProtocolError("status or parent changed during edit");
    observedDescription = currentDescription(readback.fields);
  } catch (error) {
    throw new JiraAmbiguousOutcome(
      `edit response could not be confirmed: ${error.message}`
    );
  }
  const observedChecklist = readbackChecklist(readback.fields, checklist);
  if (observedDescription !== (changes.description ?? plan.current.description))
    throw new JiraAmbiguousOutcome(
      "edit response could not be confirmed by exact description readback"
    );
  const unclear = checklist.filter(
    (field) => observedChecklist[field] !== null
  );
  if (unclear.length)
    throw new JiraAmbiguousOutcome(
      `edit response could not be confirmed by checklist readback: ${unclear.join(", ")}`
    );
  return {
    ...plan,
    state: "Completed",
    readback: {
      description: observedDescription,
      checklist: observedChecklist,
    },
  };
}
