import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, dirname } from "node:path";

import { BridgeRouteError } from "./bridge-config.mjs";

export const RECORD_SCHEMA = "t-jira-bridge-op/1";
export const JOB_SCHEMA = "t-jira-bridge-job/1";

const JOB_ID_RE = /^[0-9a-f]{32}$/;

export function bridgeStateDir(env = process.env) {
  return (
    String(env.T_JIRA_BRIDGE_STATE_DIR ?? "").trim() ||
    join(homedir(), ".t-jira", "bridge")
  );
}

function jobPath(jobId, env) {
  if (!JOB_ID_RE.test(String(jobId))) {
    throw new BridgeRouteError(
      "invalid_job_id",
      "--job-id must be a 32-hex signed job id"
    );
  }
  return join(bridgeStateDir(env), "jobs", `${jobId}.json`);
}

function readJson(path, code, hint) {
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw new BridgeRouteError(
      code,
      `Cannot read bridge state: ${error.message}`,
      { details: { path } }
    );
  }
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new BridgeRouteError(
      code,
      `Bridge state is not valid JSON: ${error.message}`,
      { details: { path }, ...(hint ? { hint } : {}) }
    );
  }
}

function writeJsonAtomic(path, body) {
  mkdirSync(dirname(path), { recursive: true });
  const temp = `${path}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(temp, body, "utf8");
  renameSync(temp, path);
}

// The binding is the Dell-side identity of one signed job: which command and
// request digest it was published for, under which route. A later --job-id
// fetch must match it before the stored receipt is exposed.
export function readJobBinding(jobId, env = process.env) {
  const path = jobPath(jobId, env);
  const record = readJson(
    path,
    "bridge_state_unreadable",
    "The job binding holds the original request identity for recovery"
  );
  if (record === null) return null;
  if (
    !record ||
    record.schema !== JOB_SCHEMA ||
    record.job_id !== jobId ||
    typeof record.command !== "string" ||
    typeof record.digest !== "string"
  ) {
    throw new BridgeRouteError(
      "bridge_state_corrupt",
      `Bridge job binding is not ${JOB_SCHEMA}`,
      {
        details: { path },
        hint: "Inspect the binding before deleting it; it binds a signed result to its request",
      }
    );
  }
  return record;
}

export function writeJobBinding(binding, env = process.env) {
  const path = jobPath(binding.job_id, env);
  writeJsonAtomic(
    path,
    JSON.stringify({
      ...binding,
      schema: JOB_SCHEMA,
      recorded_at: new Date().toISOString(),
    })
  );
  return path;
}

function recordPath(opId, env) {
  if (!/^[A-Za-z0-9._-]+$/.test(String(opId))) {
    throw new BridgeRouteError(
      "invalid_operation_id",
      "--op-id contains characters the Dell bridge store cannot name"
    );
  }
  return join(bridgeStateDir(env), "ops", `${opId}.json`);
}

export function readRecord(opId, env = process.env) {
  const path = recordPath(opId, env);
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw new BridgeRouteError(
      "bridge_state_unreadable",
      `Cannot read bridge operation record: ${error.message}`,
      { details: { path } }
    );
  }
  try {
    const record = JSON.parse(text);
    if (!record || record.schema !== RECORD_SCHEMA || record.op_id !== opId) {
      throw new Error("unexpected record shape");
    }
    return record;
  } catch (error) {
    throw new BridgeRouteError(
      "bridge_state_corrupt",
      `Bridge operation record is not ${RECORD_SCHEMA}: ${error.message}`,
      {
        details: { path },
        hint: "Inspect the record before deleting it; it holds the original JOBID for recovery",
      }
    );
  }
}

export function writeRecord(record, env = process.env) {
  const path = recordPath(record.op_id, env);
  mkdirSync(join(bridgeStateDir(env), "ops"), { recursive: true });
  const body = JSON.stringify({
    ...record,
    schema: RECORD_SCHEMA,
    updated_at: new Date().toISOString(),
  });
  const temp = `${path}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(temp, body, "utf8");
  renameSync(temp, path);
  return path;
}

export function commandEntry(record, command) {
  return record?.commands?.[command] ?? null;
}

// Confirm and resume carry the operation ID without the original batch file.
export function isBatchJob(record, command, options) {
  if (command === "create-subtask") return options.file !== undefined;
  return (
    ["confirm", "resume"].includes(command) &&
    commandEntry(record, "create-subtask")?.batch === true
  );
}

export function withCommand(record, command, entry) {
  const base = record ?? {
    schema: RECORD_SCHEMA,
    op_id: entry.op_id,
    commands: {},
  };
  return {
    ...base,
    commands: { ...(base.commands ?? {}), [command]: entry },
  };
}

export function pendingJobId(record, preferred = []) {
  if (!record?.commands) return null;
  const order = [
    ...preferred,
    ...Object.keys(record.commands).filter((key) => !preferred.includes(key)),
  ];
  for (const command of order) {
    const entry = record.commands[command];
    if (
      entry?.job_id &&
      ["submitting", "submitted", "unknown"].includes(entry.status)
    ) {
      return { command, entry };
    }
  }
  return null;
}
