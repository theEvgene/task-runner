// Result evaluation for managed Jira diagnostic probes. Pure allowlisted
// classification of probe outcomes and bridge responses; no state is written.
import {
  DIAGNOSTIC_MESSAGES,
  classifyDiagnostic,
} from "./t-jira-diagnostics.mjs";

const BRIDGE_WAIT_CODES = new Set([
  "bridge_wait_timeout",
  "BRIDGE_WAIT_TIMEOUT",
]);

function safeCode(value) {
  return typeof value === "string" && /^[A-Za-z0-9_]{1,64}$/.test(value)
    ? value
    : undefined;
}

function diagnosticFromError(error) {
  return classifyDiagnostic({
    code: error?.code ?? "UNKNOWN",
    state: error?.state,
    message: error?.message,
    hint: error?.hint,
    stage: error?.stage ?? error?.detail?.stage,
    reason: error?.reason ?? error?.detail?.reason,
    httpStatus:
      error?.http_status ??
      error?.httpStatus ??
      error?.status ??
      error?.detail?.status,
    transportError:
      error?.transport_error ??
      error?.transportError ??
      error?.cause?.transportError,
  });
}

function diagnosticFromReceipt(receipt) {
  const error =
    receipt?.error && typeof receipt.error === "object"
      ? receipt.error
      : receipt?.error
        ? { code: receipt.code, message: String(receipt.error) }
        : receipt;
  return classifyDiagnostic({
    code: error?.code ?? receipt?.code ?? "UNKNOWN",
    message: error?.message ?? receipt?.message,
    hint: error?.hint ?? receipt?.hint,
    stage: error?.stage ?? receipt?.stage,
    reason: error?.reason ?? receipt?.reason,
    httpStatus:
      error?.http_status ??
      error?.httpStatus ??
      receipt?.http_status ??
      receipt?.httpStatus,
    transportError: error?.transport_error ?? error?.transportError,
  });
}

export function failureProbe(step, command, diagnostic, extra = {}) {
  const result = {
    step,
    command,
    ok: false,
    classification: diagnostic.code,
    message:
      DIAGNOSTIC_MESSAGES[diagnostic.code] ?? DIAGNOSTIC_MESSAGES.UNKNOWN,
    retryable: diagnostic.retryable === true,
  };
  if (diagnostic.stage) result.stage = diagnostic.stage;
  if (diagnostic.reason) result.reason = diagnostic.reason;
  if (diagnostic.http_status !== undefined)
    result.http_status = diagnostic.http_status;
  return { ...result, ...extra };
}

export function probeFromError(step, command, error, extra = {}) {
  const diagnostic = diagnosticFromError(error);
  const sourceCode = safeCode(error?.code);
  return failureProbe(step, command, diagnostic, {
    ...(sourceCode ? { source_code: sourceCode } : {}),
    ...extra,
  });
}

function successProbe(step, command, classification, extra = {}) {
  return {
    step,
    command,
    ok: true,
    classification,
    message: DIAGNOSTIC_MESSAGES[classification],
    ...extra,
  };
}

function timeoutProbe(step, command, jobId, extra = {}) {
  return {
    step,
    command,
    ok: false,
    classification: "TIMEOUT",
    message: DIAGNOSTIC_MESSAGES.TIMEOUT,
    retryable: true,
    ...(jobId ? { job_id: jobId } : {}),
    ...extra,
  };
}

function timedOutPayload(payload) {
  return (
    payload.timed_out === true ||
    payload.exit_code === 124 ||
    payload.status === "timeout" ||
    payload.outcome === "timeout"
  );
}

function parsePayloadReceipt(payload) {
  const stdout = String(payload?.stdout ?? "").trim();
  if (!stdout) return { error: "empty" };
  try {
    const parsed = JSON.parse(stdout);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed))
      return { error: "invalid" };
    return { receipt: parsed };
  } catch {
    return { error: "invalid" };
  }
}

export function validAuthReceipt(receipt) {
  return (
    receipt?.ok === true &&
    receipt.outcome === "authenticated" &&
    receipt.verified === true &&
    Number.isSafeInteger(receipt.expiresAt) &&
    receipt.expiresAt > 1000000000000
  );
}

export function authSuccessProbe(step, jobId, receipt) {
  return successProbe(step, "auth-check", "AUTHENTICATED", {
    verified: true,
    expiresAt: receipt.expiresAt,
    ...(jobId ? { job_id: jobId } : {}),
  });
}

export function readSuccessProbe(step, issueKey, jobId) {
  return successProbe(step, "read-fields", "READ_OK", {
    issue: issueKey,
    comprehensive: true,
    ...(jobId ? { job_id: jobId } : {}),
  });
}

function evaluatePayload({ step, jobId, payload, expect, issueKey }) {
  const common = jobId ? { job_id: jobId } : {};
  if (!payload || typeof payload !== "object") {
    return failureProbe(
      step,
      "payload",
      {
        ...classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
      },
      common
    );
  }
  if (payload.id && payload.id !== jobId) {
    return failureProbe(
      step,
      "payload",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
      { ...common, reason: "result_id_mismatch" }
    );
  }
  if (timedOutPayload(payload)) {
    return timeoutProbe(step, "payload", jobId, {
      exit_code: Number.isInteger(payload.exit_code) ? payload.exit_code : null,
      timed_out: payload.timed_out === true,
      stdout_ignored: true,
      fetchable: false,
    });
  }
  const parsed = parsePayloadReceipt(payload);
  if (parsed.error) {
    return failureProbe(
      step,
      "payload",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
      { ...common, stdout_ignored: true }
    );
  }
  const receipt = parsed.receipt;
  if (receipt.ok === false || receipt.error !== undefined) {
    const diagnostic = diagnosticFromReceipt(receipt);
    const sourceCode = safeCode(receipt?.error?.code ?? receipt?.code);
    return failureProbe(step, "payload", diagnostic, {
      ...common,
      ...(sourceCode ? { source_code: sourceCode } : {}),
    });
  }
  if (Number.isInteger(payload.exit_code) && payload.exit_code !== 0) {
    return failureProbe(
      step,
      "payload",
      classifyDiagnostic({ code: "UNKNOWN" }),
      {
        ...common,
        exit_code: payload.exit_code,
        stdout_ignored: true,
        fetchable: false,
      }
    );
  }
  if (expect === "auto" || expect === "auth_check") {
    if (validAuthReceipt(receipt) && payload.exit_code === 0) {
      return authSuccessProbe(
        expect === "auto" ? "auth_check" : step,
        jobId,
        receipt
      );
    }
    if (expect === "auto" && receipt.completeness?.comprehensive === true) {
      const key =
        typeof receipt.key === "string" &&
        /^[A-Z][A-Z0-9_]+-\d+$/.test(receipt.key)
          ? receipt.key
          : issueKey;
      return readSuccessProbe("safe_read", key, jobId);
    }
    return failureProbe(
      step,
      "payload",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
      common
    );
  }
  if (expect === "read") {
    const valid =
      receipt.ok !== false &&
      receipt.error === undefined &&
      receipt.completeness?.comprehensive === true &&
      receipt.key === issueKey &&
      payload.exit_code === 0;
    if (valid) return readSuccessProbe(step, issueKey, jobId);
    return failureProbe(
      step,
      "payload",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
      common
    );
  }
  return failureProbe(
    step,
    "payload",
    classifyDiagnostic({ code: "UNKNOWN" }),
    common
  );
}

function evaluateBridgeResponse({ step, jobId, response, expect, issueKey }) {
  const error = response?.body?.error;
  if (
    response?.status === 3 ||
    response?.body?.outcome === "timeout" ||
    BRIDGE_WAIT_CODES.has(error?.code)
  ) {
    return timeoutProbe(step, "wait", jobId, {
      timed_out: true,
      fetchable: true,
    });
  }
  if (response?.status !== 0 || response?.body?.ok !== true) {
    const diagnostic = classifyDiagnostic({
      code: error?.code ?? "bridge_transport_refused",
      message: error?.message,
      hint: error?.hint,
      stage: error?.stage,
      reason: error?.reason,
      httpStatus: error?.http_status ?? error?.httpStatus,
    });
    return failureProbe(step, "transport", diagnostic, {
      ...(jobId ? { job_id: jobId } : {}),
      ...(safeCode(error?.code) ? { source_code: safeCode(error.code) } : {}),
    });
  }
  return evaluatePayload({
    step,
    jobId,
    payload: response.body.payload,
    expect,
    issueKey,
  });
}

export async function bridgeModules() {
  const [config, argv, client] = await Promise.all([
    import("./t_jira/bridge-config.mjs"),
    import("./t_jira/bridge-argv.mjs"),
    import("./t_jira/bridge-client.mjs"),
  ]);
  return {
    loadBridgeConfig: config.loadBridgeConfig,
    buildBridgeRequest: argv.buildBridgeRequest,
    generateJobId: argv.generateJobId,
    runBridgeJob: client.runBridgeJob,
    fetchBridgeJob: client.fetchBridgeJob,
  };
}

export function submitBridgeProbe({
  step,
  command,
  argv,
  expect,
  cfg,
  env,
  mods,
  issueKey,
}) {
  let jobId;
  try {
    const request = mods.buildBridgeRequest({
      command,
      args: argv,
      cfg,
      env,
    });
    jobId = mods.generateJobId();
    const response = mods.runBridgeJob({
      cfg,
      jobId,
      parts: request.parts,
      env: request.env,
    });
    return evaluateBridgeResponse({
      step,
      jobId,
      response,
      expect,
      issueKey,
    });
  } catch (error) {
    return probeFromError(step, command, error, jobId ? { job_id: jobId } : {});
  }
}

export function fetchBridgeProbe({ cfg, env, jobId, issueKey, mods }) {
  try {
    const response = mods.fetchBridgeJob({ cfg, jobId });
    return evaluateBridgeResponse({
      step: "fetch",
      jobId,
      response,
      expect: "auto",
      issueKey,
    });
  } catch (error) {
    return probeFromError("fetch", "fetch", error, { job_id: jobId });
  }
}
