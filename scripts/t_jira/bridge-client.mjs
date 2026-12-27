import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { BridgeRouteError } from "./bridge-config.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_HELPER = join(HERE, "bridge_runner.py");

export function helperPath(env = process.env) {
  const override = String(env.T_JIRA_BRIDGE_HELPER ?? "").trim();
  const path = override ? resolve(override) : DEFAULT_HELPER;
  if (!existsSync(path)) {
    throw new BridgeRouteError(
      "bridge_helper_missing",
      `Signed bridge helper not found: ${path}`,
      { details: { helper: path } }
    );
  }
  return path;
}

function parseHelperOutput(result) {
  const stdout = String(result.stdout ?? "").trim();
  try {
    return JSON.parse(stdout);
  } catch {
    throw new BridgeRouteError(
      "bridge_helper_failed",
      "Signed bridge helper returned unreadable output",
      {
        details: {
          exit_code: result.status,
          stage: "output",
          ...(result.signal ? { signal: result.signal } : {}),
        },
      }
    );
  }
}

export function callBridgeHelper({
  cfg,
  request,
  env = process.env,
  spawn = spawnSync,
}) {
  const helper = helperPath(env);
  const budgetMs = Math.ceil((Number(cfg.wait_seconds) + 120) * 1000);
  // The bundled runner is stdlib-only and adds its own sibling imports.
  const args = helper === DEFAULT_HELPER ? ["-I", "-S", helper] : [helper];
  const result = spawn(String(cfg.dell_python), args, {
    input: JSON.stringify(request),
    encoding: "utf8",
    timeout: budgetMs,
    maxBuffer: 16 * 1024 * 1024,
    windowsHide: true,
  });
  if (result.error?.code === "ENOENT") {
    throw new BridgeRouteError(
      "bridge_python_missing",
      `Cannot start dell_python: ${cfg.dell_python}`,
      { details: { dell_python: cfg.dell_python } }
    );
  }
  // A spawn timeout means the helper may already have published the signed
  // job. Report the wait as unknown; the caller keeps the original job id.
  if (result.error?.code === "ETIMEDOUT" || result.signal) {
    const jobId =
      typeof request?.job_id === "string" &&
      /^[0-9a-f]{32}$/.test(request.job_id)
        ? request.job_id
        : null;
    return {
      status: 3,
      body: {
        ok: false,
        outcome: "timeout",
        ...(jobId ? { job_id: jobId } : {}),
        error: {
          code: "bridge_wait_timeout",
          message: "Signed bridge wait expired; the job outcome stays unknown",
        },
      },
    };
  }
  if (result.error) {
    throw new BridgeRouteError(
      "bridge_helper_failed",
      "Signed bridge helper did not start",
      { details: { exit_code: null, stage: "start" } }
    );
  }
  return { status: result.status, body: parseHelperOutput(result) };
}

export function runBridgeJob({
  cfg,
  jobId,
  parts,
  env,
  waitSeconds,
  pollSeconds,
  spawn,
}) {
  return callBridgeHelper({
    cfg,
    spawn,
    request: {
      action: "run",
      queue_dir: cfg.queue_dir,
      key_file: cfg.key_file,
      key_format: cfg.key_format,
      cwd: cfg.lenovo_jira_working_dir,
      job_id: jobId,
      timeout_seconds: cfg.job_timeout_seconds,
      max_output_bytes: cfg.max_output_bytes,
      wait_seconds: waitSeconds ?? cfg.wait_seconds,
      poll_seconds: pollSeconds ?? cfg.poll_seconds,
      parts,
      env,
    },
  });
}

export function fetchBridgeJob({
  cfg,
  jobId,
  waitSeconds,
  pollSeconds,
  spawn,
}) {
  return callBridgeHelper({
    cfg,
    spawn,
    request: {
      action: "fetch",
      queue_dir: cfg.queue_dir,
      key_file: cfg.key_file,
      key_format: cfg.key_format,
      job_id: jobId,
      wait_seconds: waitSeconds ?? cfg.wait_seconds,
      poll_seconds: pollSeconds ?? cfg.poll_seconds,
    },
  });
}

export function receiptFromPayload(payload, jobId, command) {
  if (command === "auth-login") {
    let r;
    try {
      r = JSON.parse(payload?.stdout);
    } catch {}
    if (payload?.id === jobId && !r?.op_id && !r?.operation) {
      if (
        r?.ok === true &&
        r.outcome === "authenticated" &&
        r.verified === true &&
        Number.isSafeInteger(r.expiresAt) &&
        r.expiresAt > 1000000000000 &&
        payload.exit_code === 0
      )
        return {
          ok: true,
          outcome: "authenticated",
          verified: true,
          expiresAt: r.expiresAt,
        };
      if (
        r?.ok === false &&
        typeof r.error?.code === "string" &&
        /^JIRA_AUTH_(CONFIG|PAUSED|BUSY|LOCAL_UNAVAILABLE|LOGIN_FAILED|WORKER_CHANGED|PROVIDER_RESULT|REQUIRED)$/.test(
          r.error.code
        )
      )
        return {
          ok: false,
          next_actions: [],
          error: {
            code: r.error.code,
            message:
              r.error.code === "JIRA_AUTH_PAUSED"
                ? "Legacy pause recovery is not eligible"
                : "Managed login refused on Lenovo",
          },
        };
    }
    throw new BridgeRouteError(
      "bridge_invalid_receipt",
      "Invalid managed login receipt",
      { exitCode: 1, details: { job_id: jobId } }
    );
  }

  if (payload?.id && payload.id !== jobId)
    throw new BridgeRouteError(
      "bridge_result_id_mismatch",
      "Signed result is not bound to the requested job id",
      { exitCode: 1, details: { job_id: jobId, result_id: payload.id } }
    );
  const stdout = String(payload?.stdout ?? "").trim();
  if (!stdout) {
    const stderr = String(payload?.stderr ?? "")
      .trim()
      .slice(0, 300);
    throw new BridgeRouteError(
      "bridge_empty_stdout",
      `Lenovo job produced no receipt${stderr ? `: ${stderr}` : ""}`,
      { exitCode: 1, details: { job_id: jobId } }
    );
  }
  try {
    return JSON.parse(stdout);
  } catch (error) {
    throw new BridgeRouteError(
      "bridge_invalid_receipt",
      `Lenovo receipt is not valid JSON: ${error.message}`,
      { exitCode: 1, details: { job_id: jobId } }
    );
  }
}
