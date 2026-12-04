import { statSync, unlinkSync } from "node:fs";

import {
  BridgeRouteError,
  issueLink,
  loadBridgeConfig,
} from "./bridge-config.mjs";
import {
  buildBridgeRequest,
  dellChunkDir,
  deriveJobId,
  generateJobId,
  requestDigest,
} from "./bridge-argv.mjs";
import { fetchBridgeJob, runBridgeJob } from "./bridge-client.mjs";
import {
  commandEntry,
  pendingJobId,
  readRecord,
  withCommand,
  writeRecord,
} from "./bridge-state.mjs";

const OK_STATES = new Set(["Completed", "AwaitingConfirmation"]);
const TERMINAL_FAILURES = new Set(["MissingRequiredFields", "Stale", "Failed"]);
const ISSUE_KEY = /^[A-Z][A-Z0-9_]+-\d+$/;

function failure(error) {
  return {
    body: {
      ok: false,
      mode: "bridge",
      error: {
        code: error.code,
        message: error.message,
        ...(error.details ? { details: error.details } : {}),
      },
      ...(error.hint ? { hint: error.hint } : {}),
      next_actions: error.nextActions ?? [],
    },
    exitCode: error.exitCode,
    state: null,
    errorCode: error.code,
    errorReason: error.message,
  };
}

function firstIssueKey(options, receipt) {
  const candidates = [
    options?.issue,
    receipt?.key,
    receipt?.operation?.issueKey,
    receipt?.operation?.args?.issueKey,
    receipt?.readback?.key,
    receipt?.readback?.issueKey,
  ];
  return (
    candidates.find((value) => ISSUE_KEY.test(String(value ?? ""))) ?? null
  );
}

function linksFor(options, receipt, cfg) {
  const links = {};
  const issue = firstIssueKey(options, receipt);
  const parent = String(options?.parent ?? "");
  if (issue && issue !== parent)
    links.issue = { key: issue, url: issueLink(cfg.jira_instance, issue) };
  if (ISSUE_KEY.test(parent))
    links.parent = { key: parent, url: issueLink(cfg.jira_instance, parent) };
  return Object.keys(links).length ? links : undefined;
}

function classify(command, receipt, payload) {
  if (payload?.timed_out)
    return {
      exitCode: 1,
      state: "Unknown",
      errorCode: "BRIDGE_JOB_TIMEOUT",
      errorReason:
        "Lenovo worker timed out; the application outcome stays unknown",
    };
  if (!receipt || typeof receipt !== "object")
    return {
      exitCode: 1,
      state: null,
      errorCode: "BRIDGE_INVALID_RECEIPT",
      errorReason: "Lenovo receipt is not a JSON object",
    };
  const state = typeof receipt.state === "string" ? receipt.state : null;
  if (state) {
    const okStates = command === "confirm" ? ["Completed"] : [...OK_STATES];
    if (okStates.includes(state))
      return { exitCode: 0, state, errorCode: null, errorReason: null };
    const mapping = {
      MissingRequiredFields: "MISSING_REQUIRED_FIELDS",
      Stale: "OPERATION_STALE",
      Unknown: "OPERATION_UNKNOWN",
      UnknownOutcome: "OPERATION_UNKNOWN",
      Failed: "OPERATION_FAILED",
    };
    return {
      exitCode: 1,
      state,
      errorCode: mapping[state] ?? "UNEXPECTED_STATE",
      errorReason:
        receipt.message ||
        receipt.error ||
        `Unexpected operation state: ${state}`,
    };
  }
  if (receipt.ok === false)
    return {
      exitCode: 1,
      state: null,
      errorCode:
        typeof receipt.error?.code === "string"
          ? receipt.error.code
          : "RUNTIME_ERROR",
      errorReason: receipt.error?.message ?? "Lenovo call did not succeed",
    };
  if (
    command === "search" &&
    Array.isArray(receipt.results) &&
    receipt.results.some((item) => !item?.completeness?.complete)
  )
    return {
      exitCode: 6,
      state: null,
      errorCode: "INCOMPLETE_RESULT",
      errorReason: "One or more search terms returned incomplete results",
    };
  if (receipt.completeness && receipt.completeness.comprehensive === false)
    return {
      exitCode: 6,
      state: null,
      errorCode: "INCOMPLETE_RESULT",
      errorReason: "Result completeness is partial or truncated",
    };
  if (Number.isInteger(payload?.exit_code) && payload.exit_code !== 0)
    return {
      exitCode: 1,
      state: null,
      errorCode: "RUNTIME_ERROR",
      errorReason: "Lenovo command exited non-zero without a typed receipt",
    };
  return { exitCode: 0, state: null, errorCode: null, errorReason: null };
}

function receiptFromPayload(payload, jobId) {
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

function cleanStaged(files) {
  for (const file of files ?? []) {
    try {
      if (statSync(file).isFile()) unlinkSync(file);
    } catch {
      /* Staged files are best-effort cleanup, never a result. */
    }
  }
}

function timeoutResult({ opId, jobId, args }) {
  const message =
    "Signed bridge wait expired; the job outcome stays unknown and same-id recovery is required";
  return {
    body: {
      ok: false,
      mode: "bridge",
      state: "Unknown",
      ...(opId ? { op_id: opId } : {}),
      job_id: jobId,
      error: {
        code: "BRIDGE_WAIT_TIMEOUT",
        message,
        mutation: opId ? "unknown" : "not_attempted",
        details: { job_id: jobId },
      },
      next_actions: opId
        ? [
            { kind: "status", argv: ["status", "--op-id", opId] },
            { kind: "resume", argv: ["resume", "--op-id", opId] },
          ]
        : [
            {
              kind: "fetch",
              job_id: jobId,
              argv: [...args, "--mode", "bridge", "--job-id", jobId],
            },
          ],
    },
    exitCode: 1,
    state: "Unknown",
    errorCode: "BRIDGE_WAIT_TIMEOUT",
    errorReason: message,
  };
}

function shapeResult({
  command,
  options,
  receipt,
  payload,
  jobId,
  opId,
  cfg,
  recovered,
}) {
  const outcome = classify(command, receipt, payload);
  if (opId && receipt.op_id !== undefined && receipt.op_id !== opId)
    throw new BridgeRouteError(
      "bridge_op_id_mismatch",
      "Lenovo receipt reports a different operation id than the one requested",
      {
        exitCode: 1,
        details: { requested: opId, observed: receipt.op_id },
        hint: "Do not confirm or resume a foreign operation; start a new --op-id",
      }
    );
  const links = linksFor(options, receipt, cfg);
  const body = {
    ...receipt,
    ...(opId ? { op_id: opId } : {}),
    mode: "bridge",
    job_id: jobId,
    ...(recovered ? { recovered: true } : {}),
    ...(links ? { links } : {}),
  };
  return {
    body,
    exitCode: outcome.exitCode,
    state: outcome.state,
    errorCode: outcome.errorCode,
    errorReason: outcome.errorReason,
  };
}

function markEntry(record, command, entry, env) {
  return writeRecord(withCommand(record, command, entry), env);
}

function shouldCache(result) {
  return (
    result.exitCode === 0 ||
    TERMINAL_FAILURES.has(result.state) ||
    result.body?.error?.mutation === "not_attempted"
  );
}

export async function routeBridgeCommand({
  command,
  options,
  args,
  jobId = null,
  env = process.env,
  spawn = undefined,
  cfg: providedCfg = null,
}) {
  try {
    return await execute({
      command,
      options,
      args,
      jobId,
      env,
      spawn,
      cfg: providedCfg,
    });
  } catch (error) {
    if (error instanceof BridgeRouteError) return failure(error);
    throw error;
  }
}

async function execute({
  command,
  options,
  args,
  jobId,
  env,
  spawn,
  cfg: providedCfg,
}) {
  const cfg = providedCfg ?? loadBridgeConfig({ env });
  const chunkDir = dellChunkDir(cfg);
  if (chunkDir && !env.T_JIRA_CHUNK_DIR)
    process.env.T_JIRA_CHUNK_DIR = chunkDir;

  if (jobId) {
    const { status, body } = fetchBridgeJob({ cfg, jobId, spawn });
    if (body?.ok !== true)
      throw new BridgeRouteError(
        body?.error?.code === "bridge_wait_timeout"
          ? "BRIDGE_WAIT_TIMEOUT"
          : "bridge_fetch_failed",
        body?.error?.message ?? "Cannot read the original signed job",
        {
          exitCode: status === 3 ? 1 : 2,
          details: { job_id: jobId },
          nextActions: [
            {
              kind: "fetch",
              job_id: jobId,
              argv: [...args, "--mode", "bridge", "--job-id", jobId],
            },
          ],
        }
      );
    const receipt = receiptFromPayload(body.payload, jobId);
    return shapeResult({
      command,
      options,
      receipt,
      payload: body.payload,
      jobId,
      opId: options["op-id"] ?? null,
      cfg,
      recovered: true,
    });
  }

  const opId = options["op-id"] ?? null;
  const digest = requestDigest(command, options);
  let record = opId ? readRecord(opId, env) : null;
  const previous = opId ? commandEntry(record, command) : null;

  if (previous && previous.digest !== digest)
    throw new BridgeRouteError(
      "bridge_request_conflict",
      `--op-id ${opId} is already bound to a different ${command} request`,
      {
        hint: `Use a fresh --op-id, or run status/resume on ${opId}`,
        details: { op_id: opId, command },
        nextActions: [
          { kind: "status", argv: ["status", "--op-id", opId] },
          { kind: "resume", argv: ["resume", "--op-id", opId] },
        ],
      }
    );

  if (
    previous?.status === "completed" &&
    previous.result &&
    !["status", "resume"].includes(command)
  ) {
    return {
      ...previous.result,
      body: { ...previous.result.body, mode: "bridge", resumed: true },
    };
  }

  if (command === "status" || command === "resume") {
    const pending = pendingJobId(record, ["confirm"]);
    if (pending) {
      const { status, body } = fetchBridgeJob({
        cfg,
        jobId: pending.entry.job_id,
        waitSeconds:
          command === "status"
            ? Math.min(cfg.status_probe_seconds, cfg.wait_seconds)
            : cfg.wait_seconds,
        spawn,
      });
      if (body?.ok === true) {
        const shaped = shapeResult({
          command,
          options,
          receipt: receiptFromPayload(body.payload, pending.entry.job_id),
          payload: body.payload,
          jobId: pending.entry.job_id,
          opId,
          cfg,
          recovered: true,
        });
        if (
          command === "status" ||
          ["Completed", "AwaitingConfirmation"].includes(shaped.state)
        ) {
          if (shaped.exitCode === 0) {
            markEntry(
              record,
              pending.command,
              {
                ...pending.entry,
                status: "completed",
                result: shaped,
              },
              env
            );
          }
          return shaped;
        }
      }
    }
  }

  const staged = [];
  const request = buildBridgeRequest({
    command,
    args,
    cfg,
    opId,
    stagedOut: staged,
  });
  const readOnlyReconcile = command === "status" || command === "resume";
  const newJobId =
    opId && !readOnlyReconcile
      ? deriveJobId(opId, command, digest)
      : generateJobId();
  const entry = {
    op_id: opId,
    command,
    digest,
    job_id: newJobId,
    status: "submitting",
    issue_key: firstIssueKey(options, null),
  };
  if (opId) markEntry(record, command, entry, env);

  let response = runBridgeJob({
    cfg,
    jobId: newJobId,
    parts: request.parts,
    env: request.env,
    spawn,
  });

  if (response.body?.error?.code === "job_exists") {
    response = fetchBridgeJob({ cfg, jobId: newJobId, spawn });
  }

  if (response.status === 3 || response.body?.outcome === "timeout") {
    if (opId) markEntry(record, command, { ...entry, status: "unknown" }, env);
    return timeoutResult({ opId, jobId: newJobId, args });
  }
  if (response.status !== 0 || response.body?.ok !== true)
    throw new BridgeRouteError(
      "bridge_transport_refused",
      response.body?.error?.message ?? "Signed bridge refused the job",
      { exitCode: 2, details: { job_id: newJobId } }
    );

  const shaped = shapeResult({
    command,
    options,
    receipt: receiptFromPayload(response.body.payload, newJobId),
    payload: response.body.payload,
    jobId: newJobId,
    opId,
    cfg,
  });
  if (opId && shouldCache(shaped)) {
    markEntry(
      record,
      command,
      {
        ...entry,
        status:
          shaped.exitCode === 0
            ? "completed"
            : shaped.body?.error?.mutation === "not_attempted"
              ? "no_mutation"
              : "failed",
        result: shaped,
      },
      env
    );
    cleanStaged(staged);
  }
  if (opId && shaped.exitCode === 1 && shaped.state === "Unknown")
    markEntry(record, command, { ...entry, status: "unknown" }, env);
  return shaped;
}
