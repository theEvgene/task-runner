// Bounded metadata-only timing journal shared with scripts/operation_timings.py.
// Cross-runtime safe: mutations happen under a cross-process lock directory and
// only allowlisted metadata is stored (no raw command/paths/resource names).
import { createHash } from "node:crypto";
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";

const MAX_EVENTS = 5000;
const MAX_BYTES = 1_000_000;
const SECRET = /(password|passwd|secret|token|cookie|authorization|bearer|api[_-]?key)/gi;
const SAFE = /^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}$/;

function clean(value, limit = 160) {
  if (value === null || value === undefined) return null;
  const text = String(value).replace(/[\x00-\x1f\x7f]/g, "").trim().replace(SECRET, "<redacted>");
  if (!text) return null;
  return text.length > limit ? `${text.slice(0, limit - 3)}...` : text;
}

export function safeResourceKey(value) {
  if (value === null || value === undefined || value === "") return null;
  const text = String(value);
  if (SAFE.test(text)) return text;
  return `sha:${createHash("sha256").update(text).digest("hex").slice(0, 16)}`;
}

export function journalPath() {
  if (process.env.T_OPERATION_TIMINGS_FILE)
    return resolve(process.env.T_OPERATION_TIMINGS_FILE);
  return join(homedir(), ".config", "task-runner", "timings", "events.jsonl");
}

function argvOpId() {
  const argv = process.argv ?? [];
  const idx = argv.indexOf("--op-id");
  return idx >= 0 ? argv[idx + 1] : null;
}

function sleepSync(ms) {
  try {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
  } catch {
    /* fall through: lock retry still bounded */
  }
}

function acquireLock(target, timeoutMs = 15000) {
  const lock = `${target}.lock`;
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      mkdirSync(lock);
      return lock;
    } catch (error) {
      if (error?.code !== "EEXIST") return null;
      try {
        if (Date.now() - statSync(lock).mtimeMs > 30_000) {
          rmSync(lock, { recursive: true, force: true });
          continue;
        }
      } catch {}
      if (Date.now() >= deadline) return null;
      sleepSync(10);
    }
  }
}

export function recordTimingEvent({
  op_id,
  action_type,
  stage = "tool_call",
  run_id,
  attempt_id,
  tool = "t-jira",
  host,
  started_at,
  duration_ms,
  outcome = "ok",
  job_id = null,
  resource_key = null,
  recovered = false,
  recovered_from = null,
  clock_skew_ms = null,
}) {
  let lock = null;
  try {
    const disabled = ["0", "off", "false", "no"].includes(
      String(process.env.T_OPERATION_TIMINGS ?? "").trim().toLowerCase()
    );
    if (disabled) return null;
    const fallbackOp = argvOpId();
    const resolvedRun = clean(run_id ?? process.env.T_OPERATION_RUN_ID ?? op_id ?? fallbackOp, 120);
    const resolvedOp = clean(op_id ?? fallbackOp ?? resolvedRun, 120);
    if (!resolvedRun && !resolvedOp) return null;
    const now = started_at ?? new Date().toISOString();
    const end = Date.now();
    const startDate = new Date(now);
    const startMs = Number.isNaN(startDate.getTime()) ? end - (Number(duration_ms) || 0) : startDate.getTime();
    const startIso = new Date(startMs).toISOString();
    const event = {
      schema: "operation-timings-event/1",
      recorded_at: new Date(end).toISOString(),
      run_id: resolvedRun,
      op_id: resolvedOp,
      attempt_id: clean(attempt_id ?? process.env.T_OPERATION_ATTEMPT_ID ?? "1", 120),
      action_type: clean(action_type, 80) ?? "unknown",
      stage: clean(stage, 40) ?? "tool_call",
      tool: clean(tool, 40) ?? "unknown",
      host: clean(host ?? process.env.T_OPERATION_HOST ?? "dell", 20) ?? "dell",
      started_at: startIso,
      ended_at: typeof duration_ms === "number" ? new Date(startMs + duration_ms).toISOString() : null,
      duration_ms: typeof duration_ms === "number" ? Math.round(duration_ms * 1000) / 1000 : null,
      outcome: clean(outcome, 20) ?? "unknown",
      job_id: clean(job_id, 120),
      resource_key: safeResourceKey(resource_key),
      recovered_from: clean(recovered_from, 120),
      recovered: Boolean(recovered || recovered_from),
      clock_skew_ms: typeof clock_skew_ms === "number" ? clock_skew_ms : null,
    };
    const path = journalPath();
    mkdirSync(dirname(path), { recursive: true });
    lock = acquireLock(path);
    if (!lock) return null;
    const line = JSON.stringify(event);
    const existing = existsSync(path)
      ? readFileSync(path, "utf8").split(/\r?\n/).filter(Boolean)
      : [];
    const kept = [];
    let total = Buffer.byteLength(line, "utf8");
    for (const item of existing.slice(-(MAX_EVENTS - 1)).reverse()) {
      const size = Buffer.byteLength(item, "utf8") + 1;
      if (total + size > MAX_BYTES) break;
      kept.push(item);
      total += size;
    }
    kept.reverse();
    kept.push(line);
    const temp = `${path}.${process.pid}.tmp`;
    writeFileSync(temp, `${kept.join("\n")}\n`, "utf8");
    renameSync(temp, path);
    return path;
  } catch {
    return null;
  } finally {
    if (lock) {
      try {
        rmSync(lock, { recursive: true, force: true });
      } catch {}
    }
  }
}
