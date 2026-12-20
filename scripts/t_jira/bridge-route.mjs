import { statSync, unlinkSync } from "node:fs";
import {
  BridgeRouteError,
  issueLink,
  loadBridgeConfig,
  routeConfig,
  routeIdentity,
  sameRoute,
} from "./bridge-config.mjs";
import {
  buildBridgeRequest,
  dellChunkDir,
  deriveJobId,
  generateJobId,
  requestDigest,
} from "./bridge-argv.mjs";
import {
  receiptFromPayload,
  fetchBridgeJob,
  runBridgeJob,
} from "./bridge-client.mjs";
import {
  commandEntry,
  isBatchJob,
  pendingJobId,
  readJobBinding,
  readRecord,
  withCommand,
  writeJobBinding,
  writeRecord,
} from "./bridge-state.mjs";

const Err = BridgeRouteError;
const routeError = (
  code,
  msg,
  details = null,
  hint = null,
  next = [],
  exitCode = 2
) => new Err(code, msg, { exitCode, details, hint, nextActions: next });
const OK_STATES = new Set(["Completed", "AwaitingConfirmation"]);
const TERMINAL_FAILURES = new Set(["MissingRequiredFields", "Stale", "Failed"]);
const AUTH_COMMANDS = new Set(["auth-check", "auth-login", "auth-close"]);
const ISSUE_KEY = /^[A-Z][A-Z0-9_]+-\d+$/;

const result = (exitCode, state, errorCode, errorReason) => ({
  exitCode,
  state,
  errorCode,
  errorReason,
});
const success = () => result(0, null, null, null);
const fail = (errorCode, errorReason, state = null, exitCode = 1) =>
  result(exitCode, state, errorCode, errorReason);
const opRecovery = (opId) => [
  { kind: "status", argv: ["status", "--op-id", opId] },
  { kind: "resume", argv: ["resume", "--op-id", opId] },
];
const fetchAction = (jobId, argv) => ({ kind: "fetch", job_id: jobId, argv });

function failure(error) {
  const { code, message, details, hint, nextActions, exitCode } = error;
  return {
    body: {
      ok: false,
      mode: "bridge",
      error: { code, message, ...(details ? { details } : {}) },
      ...(hint ? { hint } : {}),
      next_actions: nextActions ?? [],
    },
    exitCode,
    state: null,
    errorCode: code,
    errorReason: message,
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

const MESSAGES = {
  timeout: "Lenovo worker timed out; the application outcome stays unknown",
  invalidReceipt: "Lenovo receipt is not a JSON object",
  authFailed: "Managed auth command did not succeed",
  authNonZero:
    "Lenovo auth command exited non-zero despite a successful receipt",
  authRequired: "Managed Jira login required",
  callFailed: "Lenovo call did not succeed",
  searchIncomplete: "One or more search terms returned incomplete results",
  partial: "Result completeness is partial or truncated",
  nonZero: "Lenovo command exited non-zero without a typed receipt",
};

function classify(command, receipt, payload) {
  // A timeout seals exit 124 / timed_out=true even if output looks successful.
  if (
    payload?.timed_out === true ||
    payload?.exit_code === 124 ||
    payload?.termination === "timeout"
  )
    return fail("BRIDGE_JOB_TIMEOUT", MESSAGES.timeout, "Unknown");
  if (!receipt || typeof receipt !== "object")
    return fail("BRIDGE_INVALID_RECEIPT", MESSAGES.invalidReceipt);
  const code =
    typeof receipt.error?.code === "string"
      ? receipt.error.code
      : "RUNTIME_ERROR";
  // Auth receipts carry auth evidence, not a Jira operation state.
  if (AUTH_COMMANDS.has(command)) {
    if (receipt.ok === false)
      return fail(code, receipt.error?.message ?? MESSAGES.authFailed);
    if (Number.isInteger(payload?.exit_code) && payload.exit_code !== 0)
      return fail("RUNTIME_ERROR", MESSAGES.authNonZero);
    return success();
  }
  const state = typeof receipt.state === "string" ? receipt.state : null;
  if (receipt.error?.code === "JIRA_AUTH_REQUIRED")
    return fail("JIRA_AUTH_REQUIRED", MESSAGES.authRequired, state);
  if (state) {
    const okStates = command === "confirm" ? ["Completed"] : [...OK_STATES];
    if (okStates.includes(state)) return result(0, state, null, null);
    const mapping = {
      MissingRequiredFields: "MISSING_REQUIRED_FIELDS",
      Stale: "OPERATION_STALE",
      Unknown: "OPERATION_UNKNOWN",
      UnknownOutcome: "OPERATION_UNKNOWN",
      Failed: "OPERATION_FAILED",
    };
    return fail(
      mapping[state] ?? "UNEXPECTED_STATE",
      receipt.message ||
        receipt.error ||
        `Unexpected operation state: ${state}`,
      state
    );
  }
  if (receipt.ok === false)
    return fail(code, receipt.error?.message ?? MESSAGES.callFailed);
  if (
    command === "search" &&
    Array.isArray(receipt.results) &&
    receipt.results.some((item) => !item?.completeness?.complete)
  )
    return fail("INCOMPLETE_RESULT", MESSAGES.searchIncomplete, null, 6);
  if (receipt.completeness && receipt.completeness.comprehensive === false)
    return fail("INCOMPLETE_RESULT", MESSAGES.partial, null, 6);
  if (Number.isInteger(payload?.exit_code) && payload.exit_code !== 0)
    return fail("RUNTIME_ERROR", MESSAGES.nonZero);
  return success();
}

function prepareChunkDir(cfg, env) {
  const dir = dellChunkDir(cfg);
  if (dir && !env.T_JIRA_CHUNK_DIR) process.env.T_JIRA_CHUNK_DIR = dir;
}

function cleanStaged(files) {
  for (const file of files ?? []) {
    try {
      if (statSync(file).isFile()) unlinkSync(file);
    } catch {}
  }
}

function recoveryActions({ opId, jobId, args }) {
  if (opId) return opRecovery(opId);
  if (jobId)
    return [
      fetchAction(jobId, [...args, "--mode", "bridge", "--job-id", jobId]),
    ];
  return [];
}

function timeoutResult(opId, jobId, args, extra = {}) {
  const { code = "BRIDGE_WAIT_TIMEOUT", reason = null, details = {} } = extra;
  const message =
    reason ??
    "Signed bridge wait expired; the job outcome stays unknown and same-id recovery is required";
  return {
    body: {
      ok: false,
      mode: "bridge",
      state: "Unknown",
      ...(opId ? { op_id: opId } : {}),
      job_id: jobId,
      error: {
        code,
        message,
        mutation: opId ? "unknown" : "not_attempted",
        details: { job_id: jobId, ...details },
      },
      next_actions: recoveryActions({ opId, jobId, args }),
    },
    exitCode: 1,
    state: "Unknown",
    errorCode: code,
    errorReason: message,
  };
}

function lostOutput(opId, jobId, args, reading) {
  return timeoutResult(opId, jobId, args, {
    code: "BRIDGE_RESPONSE_LOST",
    reason: `Signed bridge response was lost while reading the ${reading} job; the outcome stays unknown and same-id recovery is required`,
    details: { stage: "output" },
  });
}

function isTimeoutResponse(response) {
  return (
    response?.status === 3 ||
    response?.body?.outcome === "timeout" ||
    response?.body?.error?.code === "bridge_wait_timeout"
  );
}

function isLostOutputError(error) {
  return (
    error instanceof BridgeRouteError &&
    error.code === "bridge_helper_failed" &&
    error.details?.stage === "output"
  );
}

const receiptMismatch = (message, details, hint) =>
  routeError("bridge_receipt_mismatch", message, details, hint, [], 1);

function assertReceiptBinding({ command, options, opId, binding, receipt }) {
  if (!receipt || typeof receipt !== "object" || Array.isArray(receipt)) return;
  const jobId = binding?.job_id ?? null;
  const expectedCommand =
    command === "status" || command === "resume"
      ? (binding?.command ?? null)
      : command;
  if (receipt.op_id !== undefined) {
    if (!opId || receipt.op_id !== opId)
      throw routeError(
        "bridge_op_id_mismatch",
        "Signed result reports a different operation id than the one requested",
        { requested: opId, observed: receipt.op_id, job_id: jobId },
        "Do not confirm or resume a foreign operation; start a new --op-id",
        [],
        1
      );
  } else if (opId && receipt.state !== undefined && receipt.ok !== false)
    throw receiptMismatch(
      "Signed result carries an operation state without the original op-id",
      { requested: opId, observed: null, job_id: jobId },
      "Re-read the original job; do not treat this receipt as the requested operation"
    );
  if (
    expectedCommand &&
    typeof receipt.operation === "string" &&
    receipt.operation !== expectedCommand
  )
    throw receiptMismatch(
      "Signed result is for a different Jira command than the one requested",
      { requested: expectedCommand, observed: receipt.operation, job_id: jobId }
    );
  if (
    typeof options?.issue === "string" &&
    typeof receipt.key === "string" &&
    receipt.key !== options.issue
  )
    throw receiptMismatch(
      "Signed result is for a different issue than the one requested",
      { requested: options.issue, observed: receipt.key, job_id: jobId },
      "Re-read the original job for this issue; a result for another issue is never reused"
    );
}

function markEntry(record, command, entry, env, route) {
  const base = record ? { ...record, route: record.route ?? route } : null;
  const next = withCommand(base, command, entry);
  next.route = next.route ?? route;
  writeRecord(next, env);
  return next;
}

function shouldCache(result) {
  return (
    result.exitCode === 0 ||
    TERMINAL_FAILURES.has(result.state) ||
    result.body?.error?.mutation === "not_attempted"
  );
}

function cacheResult(record, entry, result, env, route) {
  markEntry(
    record,
    entry.command,
    {
      ...entry,
      status:
        result.exitCode === 0
          ? "completed"
          : result.body?.error?.mutation === "not_attempted"
            ? "no_mutation"
            : "failed",
      result,
    },
    env,
    route
  );
}

export async function routeBridgeCommand(request) {
  try {
    return await execute(request);
  } catch (error) {
    if (error instanceof BridgeRouteError) return failure(error);
    throw error;
  }
}

async function execute({
  command,
  options,
  args,
  jobId = null,
  env = process.env,
  spawn = undefined,
  cfg: providedCfg = null,
}) {
  let cfg = providedCfg ?? loadBridgeConfig({ env });
  const opId = options["op-id"] ?? null;
  const digest = requestDigest(command, options);
  const route = routeIdentity(cfg);
  let record = opId ? readRecord(opId, env) : null;
  const previous = opId ? commandEntry(record, command) : null;

  if (previous && previous.digest !== digest)
    throw routeError(
      "bridge_request_conflict",
      `--op-id ${opId} is already bound to a different ${command} request`,
      { op_id: opId, command },
      `Use a fresh --op-id, or run status/resume on ${opId}`,
      opRecovery(opId)
    );

  if (
    !jobId &&
    previous?.status === "completed" &&
    previous.result &&
    !["status", "resume"].includes(command)
  )
    return {
      ...previous.result,
      body: { ...previous.result.body, mode: "bridge", resumed: true },
    };

  const recoveryCommand = command === "status" || command === "resume";
  const legacyJob =
    record && !record.route
      ? Object.values(record.commands ?? {}).find((entry) => entry?.job_id)
      : null;
  if (legacyJob && !recoveryCommand)
    throw routeError(
      "bridge_route_unverified",
      `--op-id ${opId} was recorded before its bridge route was stored`,
      {
        op_id: opId,
        job_id: legacyJob.job_id,
        recorded_command: legacyJob.command,
      },
      "Restore the original bridge settings and use status/resume for this operation, or start a fresh --op-id",
      opRecovery(opId)
    );
  if (record?.route && !sameRoute(record.route, route)) {
    const pending = pendingJobId(record, ["confirm"]);
    const originalJob = pending?.entry.job_id ?? null;
    if (!recoveryCommand)
      throw routeError(
        "bridge_route_changed",
        `--op-id ${opId} belongs to a different signed bridge route; refusing a second submission`,
        {
          op_id: opId,
          job_id: originalJob,
          original_route: record.route,
          current_route: route,
        },
        "Restore the original bridge settings, or recover the original job id on the queue that already holds it",
        [
          ...opRecovery(opId),
          ...(originalJob
            ? [
                fetchAction(originalJob, [
                  "status",
                  "--op-id",
                  opId,
                  "--mode",
                  "bridge",
                  "--job-id",
                  originalJob,
                ]),
              ]
            : []),
        ]
      );
    cfg = routeConfig(cfg, record.route);
  }

  const effRoute = record?.route ?? route;
  prepareChunkDir(cfg, env);
  const shape = (cmd, receipt, payload, resultJobId, extra = {}) => {
    const { recovered, binding = null } = extra;
    assertReceiptBinding({ command: cmd, options, opId, binding, receipt });
    const outcome = classify(cmd, receipt, payload);
    if (outcome.errorCode === "BRIDGE_JOB_TIMEOUT")
      return timeoutResult(opId, resultJobId, args, {
        code: "BRIDGE_JOB_TIMEOUT",
        reason: outcome.errorReason,
        details: {
          exit_code: payload?.exit_code ?? null,
          timed_out: payload?.timed_out === true,
          ...(typeof payload?.termination === "string"
            ? { termination: payload.termination }
            : {}),
        },
      });
    const links = linksFor(options, receipt, cfg);
    const body = {
      ...receipt,
      ...(opId ? { op_id: opId } : {}),
      mode: "bridge",
      job_id: resultJobId,
      ...(recovered ? { recovered: true } : {}),
      ...(links ? { links } : {}),
    };
    return { body, ...outcome };
  };

  if (jobId) {
    const binding = readJobBinding(jobId, env);
    if (!binding)
      throw routeError(
        "bridge_job_unbound",
        "This bridge state has no request identity for that signed job id",
        { job_id: jobId, op_id: opId },
        "Re-run the original command; only a job published from this state may be recovered by id",
        opId ? opRecovery(opId) : []
      );
    const sameOp = (binding.op_id ?? null) === opId;
    const sameRequest =
      binding.command === command && binding.digest === digest;
    const prior = record?.commands
      ? Object.values(record.commands).find(
          (entry) => entry?.job_id === binding.job_id
        )
      : null;
    const allowedRecovery =
      recoveryCommand && sameOp && (sameRequest || Boolean(prior));
    if (!sameOp || (!sameRequest && !allowedRecovery))
      throw routeError(
        "bridge_job_mismatch",
        `Signed job ${jobId} was published for a different ${binding.command} request`,
        {
          job_id: jobId,
          requested_command: command,
          requested_op_id: opId,
          bound_command: binding.command,
          bound_op_id: binding.op_id ?? null,
          requested_digest: digest,
          bound_digest: binding.digest,
        },
        "Recover only the original signed job of this exact request; a stored result for another request is never reused",
        binding.op_id ? opRecovery(binding.op_id) : []
      );
    if (binding.route) cfg = routeConfig(cfg, binding.route);
    prepareChunkDir(cfg, env);
    const fetchNextActions = [
      fetchAction(jobId, [...args, "--mode", "bridge", "--job-id", jobId]),
    ];
    let fetched;
    try {
      fetched = fetchBridgeJob({ cfg, jobId, spawn });
    } catch (error) {
      if (isLostOutputError(error))
        return lostOutput(opId, jobId, args, "original");
      throw error;
    }
    const { status, body } = fetched;
    if (isTimeoutResponse(fetched))
      return timeoutResult(opId, jobId, args, { details: { stage: "wait" } });
    if (body?.ok !== true)
      throw routeError(
        body?.error?.code === "bridge_wait_timeout"
          ? "BRIDGE_WAIT_TIMEOUT"
          : "bridge_fetch_failed",
        command === "auth-login"
          ? "Cannot read the original signed job"
          : (body?.error?.message ?? "Cannot read the original signed job"),
        { job_id: jobId },
        null,
        fetchNextActions,
        status === 3 ? 1 : 2
      );
    const shaped = shape(
      binding.command,
      receiptFromPayload(body.payload, jobId, binding.command),
      body.payload,
      jobId,
      { recovered: true, binding }
    );
    if (prior && shouldCache(shaped))
      cacheResult(record, prior, shaped, env, effRoute);
    return shaped;
  }

  if (recoveryCommand) {
    const confirmed = commandEntry(record, "confirm");
    if (
      confirmed?.status === "completed" &&
      confirmed.result?.state === "Completed"
    )
      return confirmed.result;
    const pending = pendingJobId(record, ["confirm"]);
    if (pending) {
      const pid = pending.entry.job_id;
      let fetched;
      try {
        fetched = fetchBridgeJob({
          cfg,
          jobId: pid,
          waitSeconds:
            command === "status"
              ? Math.min(cfg.status_probe_seconds, cfg.wait_seconds)
              : cfg.wait_seconds,
          spawn,
        });
      } catch (error) {
        if (isLostOutputError(error))
          return lostOutput(opId, pid, args, "pending");
        throw error;
      }
      if (isTimeoutResponse(fetched))
        return timeoutResult(opId, pid, args, { details: { stage: "wait" } });
      if (fetched.body?.ok === true) {
        const shaped = shape(
          command,
          receiptFromPayload(fetched.body.payload, pid, command),
          fetched.body.payload,
          pid,
          { recovered: true, binding: { ...pending.entry, job_id: pid } }
        );
        if (
          command === "status" ||
          ["Completed", "AwaitingConfirmation"].includes(shaped.state)
        ) {
          if (shaped.exitCode === 0)
            cacheResult(record, pending.entry, shaped, env, effRoute);
          return shaped;
        }
      } else {
        throw routeError(
          "bridge_fetch_failed",
          fetched.body?.error?.message ??
            "Cannot read the pending signed job; same-id recovery is required",
          { job_id: pid },
          null,
          recoveryActions({ opId, jobId: pid, args }),
          fetched.status === 3 ? 1 : 2
        );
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
  const newJobId =
    opId && !recoveryCommand
      ? deriveJobId(opId, command, digest)
      : generateJobId();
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
    route: effRoute,
  };
  const bound = readJobBinding(newJobId, env);
  if (bound) {
    if (
      bound.command !== command ||
      bound.digest !== digest ||
      (bound.op_id ?? null) !== opId
    )
      throw routeError(
        "bridge_job_mismatch",
        `Signed job ${newJobId} is already bound to a different ${bound.command} request`,
        {
          job_id: newJobId,
          bound_command: bound.command,
          bound_op_id: bound.op_id ?? null,
        }
      );
  } else {
    writeJobBinding(binding, env);
  }
  if (opId) record = markEntry(record, command, entry, env, effRoute);

  const markUnknown = (target) =>
    (record = markEntry(
      record,
      command,
      { ...target, status: "unknown" },
      env,
      effRoute
    ));
  const runNext = () => {
    if (opId) markUnknown(entry);
    return timeoutResult(opId, newJobId, args, {
      code: "BRIDGE_RESPONSE_LOST",
      reason:
        "Signed bridge response was lost after submission; the job outcome stays unknown and same-id recovery is required",
      details: { stage: "output" },
    });
  };
  let response;
  try {
    response = runBridgeJob({
      cfg:
        batch && cfg.use_default_job_timeout
          ? { ...cfg, job_timeout_seconds: 600 }
          : cfg,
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
    return timeoutResult(opId, newJobId, args);
  }
  if (response.status !== 0 || response.body?.ok !== true)
    throw routeError(
      "bridge_transport_refused",
      command === "auth-login"
        ? "Signed bridge refused the job"
        : (response.body?.error?.message ?? "Signed bridge refused the job"),
      { job_id: newJobId }
    );

  const shaped = shape(
    command,
    receiptFromPayload(response.body.payload, newJobId, command),
    response.body.payload,
    newJobId,
    { binding }
  );
  if (opId && shouldCache(shaped)) {
    cacheResult(record, entry, shaped, env, effRoute);
    cleanStaged(staged);
  }
  if (opId && shaped.exitCode === 1 && shaped.state === "Unknown")
    markUnknown(entry);
  return shaped;
}
