import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

import { BridgeRouteError } from "./bridge-config.mjs";

export const RECORD_SCHEMA = "t-jira-bridge-op/1";

export function bridgeStateDir(env = process.env) {
  return (
    String(env.T_JIRA_BRIDGE_STATE_DIR ?? "").trim() ||
    join(homedir(), ".t-jira", "bridge")
  );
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
