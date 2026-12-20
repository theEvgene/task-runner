import { statSync, unlinkSync } from "node:fs";
import { BridgeRouteError, issueLink, loadBridgeConfig, routeConfig, routeIdentity, sameRoute } from "./bridge-config.mjs";
import { buildBridgeRequest, dellChunkDir, deriveJobId, generateJobId, requestDigest } from "./bridge-argv.mjs";
import { receiptFromPayload, fetchBridgeJob, runBridgeJob } from "./bridge-client.mjs";
import { commandEntry, isBatchJob, pendingJobId, readJobBinding, readRecord, withCommand, writeJobBinding, writeRecord } from "./bridge-state.mjs";

const OK_STATES = new Set(["Completed", "AwaitingConfirmation"]);
const TERMINAL_FAILURES = new Set(["MissingRequiredFields", "Stale", "Failed"]);
const AUTH_COMMANDS = new Set(["auth-check", "auth-login", "auth-close"]);
const ISSUE_KEY = /^[A-Z][A-Z0-9_]+-\d+$/;

const result = (exitCode, state, errorCode, errorReason) => ({ exitCode, state, errorCode, errorReason });
const success = () => result(0, null, null, null);
const opRecovery = (opId) => [
  { kind: "status", argv: ["status", "--op-id", opId] },
  { kind: "resume", argv: ["resume", "--op-id", opId] },
];

function failure(error) {
  return {
    body: {
      ok: false,
      mode: "bridge",
      error: { code: error.code, message: error.message, ...(error.details ? { details: error.details } : {}) },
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
    receipt?.issue?.key,
    receipt?.operation?.issueKey,
    receipt?.operation?.args?.issueKey,
    receipt?.readback?.key,
    receipt?.readback?.issueKey,
  ];
  return candidates.find((value) => ISSUE_KEY.test(String(value ?? ""))) ?? null;
}

function linksFor(options, receipt, cfg) {
  const links = {};
  const issue = firstIssueKey(options, receipt);
  const parent = String(options?.parent ?? "");
  if (issue && issue !== parent) links.issue = { key: issue, url: issueLink(cfg.jira_instance, issue) };
  if (ISSUE_KEY.test(parent)) links.parent = { key: parent, url: issueLink(cfg.jira_instance, parent) };
  return Object.keys(links).length ? links : undefined;
}

function classify(command, receipt, payload) {
  // A timeout seals exit 124 / timed_out=true even if output looks successful.
  if (payload?.timed_out === true || payload?.exit_code === 124 || payload?.termination === "timeout")
    return result(1, "Unknown", "BRIDGE_JOB_TIMEOUT", "Lenovo worker timed out; the application outcome stays unknown");
  if (!receipt || typeof receipt !== "object")
    return result(1, null, "BRIDGE_INVALID_RECEIPT", "Lenovo receipt is not a JSON object");
  // Auth receipts carry auth evidence, not a Jira operation state.
  if (AUTH_COMMANDS.has(command)) {
    if (receipt.ok === false)
      return result(1, null, typeof receipt.error?.code === "string" ? receipt.error.code : "RUNTIME_ERROR", receipt.error?.message ?? "Managed auth command did not succeed");
    if (Number.isInteger(payload?.exit_code) && payload.exit_code !== 0)
      return result(1, null, "RUNTIME_ERROR", "Lenovo auth command exited non-zero without a typed receipt");
    return success();
  }
  const state = typeof receipt.state === "string" ? receipt.state : null;
  if (receipt.error?.code === "JIRA_AUTH_REQUIRED") return result(1, state, "JIRA_AUTH_REQUIRED", "Managed Jira login required");
  if (state) {
    const okStates = command === "confirm" ? ["Completed"] : [...OK_STATES];
    if (okStates.includes(state)) return result(0, state, null, null);
    const mapping = { MissingRequiredFields: "MISSING_REQUIRED_FIELDS", Stale: "OPERATION_STALE", Unknown: "OPERATION_UNKNOWN", UnknownOutcome: "OPERATION_UNKNOWN", Failed: "OPERATION_FAILED" };
    return result(1, state, mapping[state] ?? "UNEXPECTED_STATE", receipt.message || receipt.error || `Unexpected operation state: ${state}`);
  }
  if (receipt.ok === false)
    return result(1, null, typeof receipt.error?.code === "string" ? receipt.error.code : "RUNTIME_ERROR", receipt.error?.message ?? "Lenovo call did not succeed");
  if (command === "search" && Array.isArray(receipt.results) && receipt.results.some((item) => !item?.completeness?.complete))
    return result(6, null, "INCOMPLETE_RESULT", "One or more search terms returned incomplete results");
  if (receipt.completeness && receipt.completeness.comprehensive === false)
    return result(6, null, "INCOMPLETE_RESULT", "Result completeness is partial or truncated");
  if (Number.isInteger(payload?.exit_code) && payload.exit_code !== 0)
    return result(1, null, "RUNTIME_ERROR", "Lenovo command exited non-zero without a typed receipt");
  return success();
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

function recoveryActions({ opId, jobId, args }) {
  if (opId) return opRecovery(opId);
  if (jobId) return [{ kind: "fetch", job_id: jobId, argv: [...args, "--mode", "bridge", "--job-id", jobId] }];
  return [];
}

function timeoutResult({ opId, jobId, args, code = "BRIDGE_WAIT_TIMEOUT", reason = null, details = {} }) {
  const message = reason ?? "Signed bridge wait expired; the job outcome stays unknown and same-id recovery is required";
  return {
    body: {
      ok: false,
      mode: "bridge",
      state: "Unknown",
      ...(opId ? { op_id: opId } : {}),
      job_id: jobId,
      error: { code, message, mutation: opId ? "unknown" : "not_attempted", details: { job_id: jobId, ...details } },
      next_actions: recoveryActions({ opId, jobId, args }),
    },
    exitCode: 1,
    state: "Unknown",
    errorCode: code,
    errorReason: message,
  };
}

function lostOutput({ opId, jobId, args, reading }) {
  return timeoutResult({
    opId, jobId, args,
    code: "BRIDGE_RESPONSE_LOST",
    reason: `Signed bridge response was lost while reading the ${reading} job; the outcome stays unknown and same-id recovery is required`,
    details: { stage: "output" },
  });
}

function isTimeoutResponse(response) {
  return response?.status === 3 || response?.body?.outcome === "timeout" || response?.body?.error?.code === "bridge_wait_timeout";
}

function isLostOutputError(error) {
  return error instanceof BridgeRouteError && error.code === "bridge_helper_failed" && error.details?.stage === "output";
}

function receiptMismatch(message, details, hint) {
  return new BridgeRouteError("bridge_receipt_mismatch", message, { exitCode: 1, details, hint });
}

// A signed result only satisfies the request it was published for.
function assertReceiptBinding({ command, options, opId, binding, receipt }) {
  if (!receipt || typeof receipt !== "object" || Array.isArray(receipt)) return;
  const jobId = binding?.job_id ?? null;
  const expectedCommand = command === "status" || command === "resume" ? (binding?.command ?? null) : command;
  if (receipt.op_id !== undefined) {
    if (!opId || receipt.op_id !== opId)
      throw new BridgeRouteError("bridge_op_id_mismatch", "Signed result reports a different operation id than the one requested", {
        exitCode: 1,
        details: { requested: opId, observed: receipt.op_id, job_id: jobId },
        hint: "Do not confirm or resume a foreign operation; start a new --op-id",
      });
  } else if (opId && receipt.state !== undefined && receipt.ok !== false)
    throw receiptMismatch(
      "Signed result carries an operation state without the original op-id",
      { requested: opId, observed: null, job_id: jobId },
      "Re-read the original job; do not treat this receipt as the requested operation"
    );
  if (expectedCommand && typeof receipt.operation === "string" && receipt.operation !== expectedCommand)
    throw receiptMismatch("Signed result is for a different Jira command than the one requested", {
      requested: expectedCommand, observed: receipt.operation, job_id: jobId,
    });
  if (typeof options?.issue === "string" && typeof receipt.key === "string" && receipt.key !== options.issue)
    throw receiptMismatch(
      "Signed result is for a different issue than the one requested",
      { requested: options.issue, observed: receipt.key, job_id: jobId },
      "Re-read the original job for this issue; a result for another issue is never reused"
    );
}

function shapeResult({ command, options, args, receipt, payload, jobId, opId, cfg, recovered, binding = null }) {
  assertReceiptBinding({ command, options, opId, binding, receipt });
  const outcome = classify(command, receipt, payload);
  if (outcome.errorCode === "BRIDGE_JOB_TIMEOUT")
    return timeoutResult({
      opId, jobId, args,
      code: "BRIDGE_JOB_TIMEOUT",
      reason: outcome.errorReason,
      details: {
        exit_code: payload?.exit_code ?? null,
        timed_out: payload?.timed_out === true,
        ...(typeof payload?.termination === "string" ? { termination: payload.termination } : {}),
      },
    });
  const links = linksFor(options, receipt, cfg);
  const body = {
    ...receipt,
    ...(opId ? { op_id: opId } : {}),
    mode: "bridge",
    job_id: jobId,
    ...(recovered ? { recovered: true } : {}),
    ...(links ? { links } : {}),
  };
  return { body, exitCode: outcome.exitCode, state: outcome.state, errorCode: outcome.errorCode, errorReason: outcome.errorReason };
}

function markEntry(record, command, entry, env, route) {
  const base = record ? { ...record, route: record.route ?? route } : null;
  const next = withCommand(base, command, entry);
  next.route = next.route ?? route;
  writeRecord(next, env);
  return next;
}

function shouldCache(result) {
  return result.exitCode === 0 || TERMINAL_FAILURES.has(result.state) || result.body?.error?.mutation === "not_attempted";
}

function cacheResult(record, entry, result, env, route) {
  markEntry(
    record,
    entry.command,
    {
      ...entry,
      status: result.exitCode === 0 ? "completed" : result.body?.error?.mutation === "not_attempted" ? "no_mutation" : "failed",
      result,
    },
    env,
    route
  );
}

export async function routeBridgeCommand({ command, options, args, jobId = null, env = process.env, spawn = undefined, cfg: providedCfg = null }) {
  try {
    return await execute({ command, options, args, jobId, env, spawn, cfg: providedCfg });
  } catch (error) {
    if (error instanceof BridgeRouteError) return failure(error);
    throw error;
  }
}

async function execute({ command, options, args, jobId, env, spawn, cfg: providedCfg }) {
  let cfg = providedCfg ?? loadBridgeConfig({ env });
  const opId = options["op-id"] ?? null;
  const digest = requestDigest(command, options);
  const route = routeIdentity(cfg);
  let record = opId ? readRecord(opId, env) : null;
  const previous = opId ? commandEntry(record, command) : null;

  if (previous && previous.digest !== digest)
    throw new BridgeRouteError("bridge_request_conflict", `--op-id ${opId} is already bound to a different ${command} request`, {
      hint: `Use a fresh --op-id, or run status/resume on ${opId}`,
      details: { op_id: opId, command },
      nextActions: opRecovery(opId),
    });

  if (!jobId && previous?.status === "completed" && previous.result && !["status", "resume"].includes(command))
    return { ...previous.result, body: { ...previous.result.body, mode: "bridge", resumed: true } };

  // Recover on the original authorized route.
  const recoveryCommand = command === "status" || command === "resume";
  const legacyJob = record && !record.route ? Object.values(record.commands ?? {}).find((entry) => entry?.job_id) : null;
  if (legacyJob && !recoveryCommand)
    throw new BridgeRouteError("bridge_route_unverified", `--op-id ${opId} was recorded before its bridge route was stored`, {
      exitCode: 2,
      hint: "Restore the original bridge settings and use status/resume for this operation, or start a fresh --op-id",
      details: { op_id: opId, job_id: legacyJob.job_id, recorded_command: legacyJob.command },
      nextActions: opRecovery(opId),
    });
  if (record?.route && !sameRoute(record.route, route)) {
    const pending = pendingJobId(record, ["confirm"]);
    const originalJob = pending?.entry.job_id ?? null;
    if (!recoveryCommand)
      throw new BridgeRouteError("bridge_route_changed", `--op-id ${opId} belongs to a different signed bridge route; refusing a second submission`, {
        exitCode: 2,
        hint: "Restore the original bridge settings, or recover the original job id on the queue that already holds it",
        details: { op_id: opId, job_id: originalJob, original_route: record.route, current_route: route },
        nextActions: [
          ...opRecovery(opId),
          ...(originalJob
            ? [{ kind: "fetch", job_id: originalJob, argv: ["status", "--op-id", opId, "--mode", "bridge", "--job-id", originalJob] }]
            : []),
        ],
      });
    cfg = routeConfig(cfg, record.route);
  }

  const effectiveRoute = record?.route ?? route;
  const chunkDir = dellChunkDir(cfg);
  if (chunkDir && !env.T_JIRA_CHUNK_DIR) process.env.T_JIRA_CHUNK_DIR = chunkDir;

  if (jobId) {
    const binding = readJobBinding(jobId, env);
    if (!binding)
      throw new BridgeRouteError("bridge_job_unbound", "This bridge state has no request identity for that signed job id", {
        exitCode: 2,
        hint: "Re-run the original command; only a job published from this state may be recovered by id",
        details: { job_id: jobId, op_id: opId },
        nextActions: opId ? opRecovery(opId) : [],
      });
    const sameOp = (binding.op_id ?? null) === opId;
    const sameRequest = binding.command === command && binding.digest === digest;
    const recordedEntry = record?.commands ? Object.values(record.commands).find((entry) => entry?.job_id === binding.job_id) : null;
    const allowedRecovery = recoveryCommand && sameOp && (sameRequest || Boolean(recordedEntry));
    if (!sameOp || (!sameRequest && !allowedRecovery))
      throw new BridgeRouteError("bridge_job_mismatch", `Signed job ${jobId} was published for a different ${binding.command} request`, {
        exitCode: 2,
        hint: "Recover only the original signed job of this exact request; a stored result for another request is never reused",
        details: {
          job_id: jobId,
          requested_command: command,
          requested_op_id: opId,
          bound_command: binding.command,
          bound_op_id: binding.op_id ?? null,
          requested_digest: digest,
          bound_digest: binding.digest,
        },
        nextActions: binding.op_id ? opRecovery(binding.op_id) : [],
      });
    if (binding.route) cfg = routeConfig(cfg, binding.route);
    const effectiveChunkDir = dellChunkDir(cfg);
    if (effectiveChunkDir && !env.T_JIRA_CHUNK_DIR) process.env.T_JIRA_CHUNK_DIR = effectiveChunkDir;
    const fetchNextActions = [{ kind: "fetch", job_id: jobId, argv: [...args, "--mode", "bridge", "--job-id", jobId] }];
    let fetched;
    try {
      fetched = fetchBridgeJob({ cfg, jobId, spawn });
    } catch (error) {
      if (isLostOutputError(error)) return lostOutput({ opId, jobId, args, reading: "original" });
      throw error;
    }
    const { status, body } = fetched;
    if (isTimeoutResponse(fetched)) return timeoutResult({ opId, jobId, args, details: { stage: "wait" } });
    if (body?.ok !== true)
      throw new BridgeRouteError(
        body?.error?.code === "bridge_wait_timeout" ? "BRIDGE_WAIT_TIMEOUT" : "bridge_fetch_failed",
        command === "auth-login" ? "Cannot read the original signed job" : (body?.error?.message ?? "Cannot read the original signed job"),
        { exitCode: status === 3 ? 1 : 2, details: { job_id: jobId }, nextActions: fetchNextActions }
      );
    const shaped = shapeResult({
      command: binding.command,
      options, args,
      receipt: receiptFromPayload(body.payload, jobId, binding.command),
      payload: body.payload,
      jobId, opId, cfg,
      recovered: true,
      binding,
    });
    if (recordedEntry && shouldCache(shaped)) cacheResult(record, recordedEntry, shaped, env, effectiveRoute);
    return shaped;
  }

  if (recoveryCommand) {
    const confirmed = commandEntry(record, "confirm");
    if (confirmed?.status === "completed" && confirmed.result?.state === "Completed") return confirmed.result;
    const pending = pendingJobId(record, ["confirm"]);
    if (pending) {
      let fetched;
      try {
        fetched = fetchBridgeJob({
          cfg,
          jobId: pending.entry.job_id,
          waitSeconds: command === "status" ? Math.min(cfg.status_probe_seconds, cfg.wait_seconds) : cfg.wait_seconds,
          spawn,
        });
      } catch (error) {
        if (isLostOutputError(error)) return lostOutput({ opId, jobId: pending.entry.job_id, args, reading: "pending" });
        throw error;
      }
      if (isTimeoutResponse(fetched))
        return timeoutResult({ opId, jobId: pending.entry.job_id, args, details: { stage: "wait" } });
      if (fetched.body?.ok === true) {
        const shaped = shapeResult({
          command,
          options, args,
          receipt: receiptFromPayload(fetched.body.payload, pending.entry.job_id, command),
          payload: fetched.body.payload,
          jobId: pending.entry.job_id,
          opId, cfg,
          recovered: true,
          binding: { ...pending.entry, job_id: pending.entry.job_id },
        });
        if (command === "status" || ["Completed", "AwaitingConfirmation"].includes(shaped.state)) {
          if (shaped.exitCode === 0) cacheResult(record, pending.entry, shaped, env, effectiveRoute);
          return shaped;
        }
      } else {
        throw new BridgeRouteError(
          "bridge_fetch_failed",
          fetched.body?.error?.message ?? "Cannot read the pending signed job; same-id recovery is required",
          {
            exitCode: fetched.status === 3 ? 1 : 2,
            details: { job_id: pending.entry.job_id },
            nextActions: recoveryActions({ opId, jobId: pending.entry.job_id, args }),
          }
        );
      }
    }
  }

  const staged = [];
  const request = buildBridgeRequest({ command, args, cfg, opId, stagedOut: staged });
  const newJobId = opId && !recoveryCommand ? deriveJobId(opId, command, digest) : generateJobId();
  const batch = isBatchJob(record, command, options);
  const entry = {
    ...(batch ? { batch: true } : {}),
    op_id: opId,
    command,
    digest,
    job_id: newJobId,
    status: "submitting",
    issue_key: firstIssueKey(options, null),
  };
  const binding = {
    job_id: newJobId,
    op_id: opId,
    command,
    digest,
    issue_key: entry.issue_key,
    route: effectiveRoute,
  };
  const existingBinding = readJobBinding(newJobId, env);
  if (existingBinding) {
    if (existingBinding.command !== command || existingBinding.digest !== digest || (existingBinding.op_id ?? null) !== opId)
      throw new BridgeRouteError("bridge_job_mismatch", `Signed job ${newJobId} is already bound to a different ${existingBinding.command} request`, {
        exitCode: 2,
        details: { job_id: newJobId, bound_command: existingBinding.command, bound_op_id: existingBinding.op_id ?? null },
      });
  } else {
    writeJobBinding(binding, env);
  }
  if (opId) record = markEntry(record, command, entry, env, effectiveRoute);

  const markUnknown = (target) => (record = markEntry(record, command, { ...target, status: "unknown" }, env, effectiveRoute));
  const runNext = () => {
    if (opId) markUnknown(entry);
    return timeoutResult({
      opId, jobId: newJobId, args,
      code: "BRIDGE_RESPONSE_LOST",
      reason: "Signed bridge response was lost after submission; the job outcome stays unknown and same-id recovery is required",
      details: { stage: "output" },
    });
  };
  let response;
  try {
    response = runBridgeJob({
      cfg: batch && cfg.use_default_job_timeout ? { ...cfg, job_timeout_seconds: 600 } : cfg,
      jobId: newJobId,
      parts: request.parts,
      env: request.env,
      spawn,
    });
  } catch (error) {
    if (isLostOutputError(error)) return runNext();
    throw error;
  }

  if (response.body?.error?.code === "job_exists") {
    try {
      response = fetchBridgeJob({ cfg, jobId: newJobId, spawn });
    } catch (error) {
      if (isLostOutputError(error)) return runNext();
      throw error;
    }
  }

  if (isTimeoutResponse(response)) {
    if (opId) markUnknown(entry);
    return timeoutResult({ opId, jobId: newJobId, args });
  }
  if (response.status !== 0 || response.body?.ok !== true)
    throw new BridgeRouteError(
      "bridge_transport_refused",
      command === "auth-login" ? "Signed bridge refused the job" : (response.body?.error?.message ?? "Signed bridge refused the job"),
      { exitCode: 2, details: { job_id: newJobId } }
    );

  const shaped = shapeResult({
    command,
    options, args,
    receipt: receiptFromPayload(response.body.payload, newJobId, command),
    payload: response.body.payload,
    jobId: newJobId,
    opId, cfg, binding,
  });
  if (opId && shouldCache(shaped)) {
    cacheResult(record, entry, shaped, env, effectiveRoute);
    cleanStaged(staged);
  }
  if (opId && shaped.exitCode === 1 && shaped.state === "Unknown") markUnknown(entry);
  return shaped;
}
