// Pure diagnostic vocabulary and safe next-action builder for managed Jira
// session checks. It never emits raw provider/bridge messages, URLs, cookies,
// OTP values or credentials, and it never recommends replaying a write.
import { AUTH_STAGES, AUTH_REASONS } from "./t-jira-auth-core.mjs";

export const CANONICAL_DIAGNOSTIC_CODES = Object.freeze([
  "NETWORK_UNAVAILABLE",
  "BROKER_NOT_RUNNING",
  "WORKER_EPOCH_CHANGED",
  "AUTH_EXPIRED",
  "AUTH_BUSY",
  "AUTH_INTERACTION_REQUIRED",
]);

export const DIAGNOSTIC_MESSAGES = Object.freeze({
  NETWORK_UNAVAILABLE: "Jira network or signed bridge transport is unavailable",
  BROKER_NOT_RUNNING: "The local Lenovo authentication broker is not running",
  WORKER_EPOCH_CHANGED:
    "The Lenovo worker epoch changed; verify the binding again",
  AUTH_EXPIRED: "The managed Jira session expired or requires login",
  AUTH_BUSY: "Another local authentication operation holds the session lock",
  AUTH_INTERACTION_REQUIRED:
    "Interactive managed login on the Lenovo terminal is required",
  AUTHENTICATED: "Managed Jira session is verified",
  READ_OK: "Safe Jira read completed",
  OK: "Jira diagnostic probe completed",
  TIMEOUT: "The operation or wait timed out; stdout is not success",
  AUTH_CONFIG: "Managed Jira authentication configuration is invalid",
  ROUTE_UNAVAILABLE: "The configured managed Jira route is unavailable",
  LOCAL_UNAVAILABLE:
    "Local Lenovo worker identity or protected session profile directory is unavailable; check them locally on Lenovo",
  INCOMPLETE_RESULT: "The safe read did not complete comprehensively",
  UNKNOWN: "The Jira diagnostic state is unknown",
});

const RETRYABLE = new Set(["NETWORK_UNAVAILABLE", "AUTH_BUSY", "TIMEOUT"]);
const LOGIN_CODES = new Set(["AUTH_EXPIRED", "AUTH_INTERACTION_REQUIRED"]);
const RECOVERY_CODES = new Set(["BROKER_NOT_RUNNING", "WORKER_EPOCH_CHANGED"]);
const FAILURE_STATES = new Set([
  "NETWORK_UNAVAILABLE",
  "BROKER_NOT_RUNNING",
  "WORKER_EPOCH_CHANGED",
  "AUTH_EXPIRED",
  "AUTH_BUSY",
  "AUTH_INTERACTION_REQUIRED",
]);
const LOCAL_UNAVAILABLE_CODES = new Set([
  "JIRA_AUTH_LOCAL_UNAVAILABLE",
  "LOCAL_UNAVAILABLE",
]);

function boundedText(value, limit = 2048) {
  return typeof value === "string" ? value.slice(0, limit) : "";
}

function allowStage(value) {
  return typeof value === "string" && AUTH_STAGES.includes(value)
    ? value
    : undefined;
}

function allowReason(value) {
  return typeof value === "string" && AUTH_REASONS.includes(value)
    ? value
    : undefined;
}

function allowFailureState(value) {
  return typeof value === "string" && FAILURE_STATES.has(value)
    ? value
    : undefined;
}

function allowHttpStatus(value) {
  return Number.isInteger(value) && value >= 100 && value <= 599
    ? value
    : undefined;
}

// Accept an error-like object, a receipt error, or a bridge payload summary.
// Raw message text is inspected only to classify a fixed condition and is
// never copied into the returned object.
export function classifyDiagnostic(input = {}) {
  const sourceError =
    input?.error && typeof input.error === "object" ? input.error : {};
  const detail =
    input?.detail && typeof input.detail === "object"
      ? input.detail
      : input?.diagnostic && typeof input.diagnostic === "object"
        ? input.diagnostic
        : {};
  const rawCode = boundedText(
    input?.code ?? sourceError.code ?? detail.code,
    128
  ).trim();
  const upper = rawCode.toUpperCase();
  const message = (
    boundedText(input?.message ?? sourceError.message) +
    " " +
    boundedText(input?.hint ?? sourceError.hint)
  ).toLowerCase();
  const stage = allowStage(input?.stage ?? detail.stage ?? sourceError.stage);
  const reason = allowReason(
    input?.reason ?? detail.reason ?? sourceError.reason
  );
  const state = allowFailureState(
    input?.state ?? detail.state ?? sourceError.state
  );
  const httpStatus = allowHttpStatus(
    input?.httpStatus ??
      input?.http_status ??
      detail.http_status ??
      sourceError.httpStatus ??
      sourceError.http_status ??
      input?.status
  );
  const transportError =
    input?.transportError ??
    input?.transport_error ??
    sourceError.transportError ??
    input?.cause?.transportError;
  const timedOut =
    input?.timed_out === true ||
    input?.timedOut === true ||
    input?.exit_code === 124 ||
    input?.exitCode === 124;

  let code;
  if (
    timedOut ||
    [
      "TIMEOUT",
      "BRIDGE_WAIT_TIMEOUT",
      "BRIDGE_JOB_TIMEOUT",
      "ETIMEDOUT",
    ].includes(upper) ||
    transportError === "timeout"
  ) {
    code = "TIMEOUT";
  } else if (
    ["BROKER_NOT_RUNNING", "JIRA_AUTH_BROKER_NOT_RUNNING"].includes(upper) ||
    (LOCAL_UNAVAILABLE_CODES.has(upper) &&
      /broker|econnrefused|connect/.test(message))
  ) {
    code = "BROKER_NOT_RUNNING";
  } else if (state) {
    code = state;
  } else if (["AUTH_BUSY", "JIRA_AUTH_BUSY"].includes(upper)) {
    code = "AUTH_BUSY";
  } else if (
    ["WORKER_EPOCH_CHANGED", "JIRA_AUTH_WORKER_CHANGED"].includes(upper)
  ) {
    code = "WORKER_EPOCH_CHANGED";
  } else if (
    [
      "AUTH_INTERACTION_REQUIRED",
      "JIRA_AUTH_INTERACTION_REQUIRED",
      "JIRA_AUTH_PAUSED",
      "OTP_REQUIRED",
      "JIRA_AUTH_OTP_REQUIRED",
      "TOTP_REQUIRED",
    ].includes(upper) ||
    (upper === "JIRA_AUTH_LOGIN_FAILED" &&
      (["otp-request", "otp-action"].includes(stage) ||
        ["otp", "enrollment"].includes(reason)))
  ) {
    code = "AUTH_INTERACTION_REQUIRED";
  } else if (LOCAL_UNAVAILABLE_CODES.has(upper)) {
    code = "LOCAL_UNAVAILABLE";
  } else if (
    ["AUTH_EXPIRED", "JIRA_AUTH_EXPIRED"].includes(upper) ||
    (upper === "JIRA_AUTH_REQUIRED" &&
      !(stage === "proof" && ["request", "timeout"].includes(reason)) &&
      transportError !== "network" &&
      transportError !== "timeout")
  ) {
    code = "AUTH_EXPIRED";
  } else if (
    ["JIRA_AUTH_REQUIRED"].includes(upper) &&
    stage === "proof" &&
    (reason === "request" ||
      reason === "timeout" ||
      transportError === "network" ||
      transportError === "timeout")
  ) {
    code = "NETWORK_UNAVAILABLE";
  } else if (
    [
      "NETWORK_UNAVAILABLE",
      "JIRA_NETWORK_UNAVAILABLE",
      "NETWORK_ERROR",
      "ENOTFOUND",
      "ECONNRESET",
      "ECONNREFUSED",
      "EAI_AGAIN",
      "ENETUNREACH",
      "BRIDGE_TRANSPORT_REFUSED",
      "BRIDGE_HELPER_FAILED",
      "BRIDGE_PYTHON_MISSING",
    ].includes(upper) ||
    transportError === "network" ||
    ["JIRA_SPIRIT_TIMEOUT", "JIRA_SPIRIT_SPAWN", "JIRA_SPIRIT_FAILED"].includes(
      upper
    )
  ) {
    code = "NETWORK_UNAVAILABLE";
  } else if (
    [
      "BRIDGE_CONFIG_MISSING",
      "BRIDGE_CONFIG_INVALID",
      "BRIDGE_RUNTIME_MISSING",
      "BRIDGE_HELPER_MISSING",
      "ROUTE_UNAVAILABLE",
      "INVALID_TRANSPORT_FLAG",
    ].includes(upper)
  ) {
    code = "ROUTE_UNAVAILABLE";
  } else if (
    [
      "AUTH_CONFIG",
      "JIRA_AUTH_CONFIG",
      "JIRA_SPIRIT_CONFIG",
      "JIRA_SPIRIT_MISSING",
    ].includes(upper)
  ) {
    code = "AUTH_CONFIG";
  } else if (
    upper === "JIRA_SPIRIT_AUTH" ||
    ((httpStatus === 401 || httpStatus === 403) &&
      upper === "JIRA_AUTH_REQUIRED")
  ) {
    code = "AUTH_EXPIRED";
  } else if (upper === "INCOMPLETE_RESULT") {
    code = "INCOMPLETE_RESULT";
  } else {
    code = upper === "JIRA_AUTH_REQUIRED" ? "AUTH_EXPIRED" : "UNKNOWN";
  }

  const result = {
    code,
    message: DIAGNOSTIC_MESSAGES[code] ?? DIAGNOSTIC_MESSAGES.UNKNOWN,
    retryable: RETRYABLE.has(code),
  };
  if (stage) result.stage = stage;
  if (reason) result.reason = reason;
  if (httpStatus !== undefined) result.http_status = httpStatus;
  return result;
}

export function diagnosticFromProbe(probe) {
  if (!probe || typeof probe !== "object") {
    return classifyDiagnostic({ code: "UNKNOWN" });
  }
  return classifyDiagnostic({
    code: probe.classification,
    stage: probe.stage,
    reason: probe.reason,
    httpStatus: probe.http_status,
    timed_out: probe.timed_out,
    exit_code: probe.exit_code,
  });
}

export function errorFromDiagnostic(diagnostic) {
  const value =
    diagnostic && typeof diagnostic === "object"
      ? diagnostic
      : classifyDiagnostic({ code: "UNKNOWN" });
  return {
    code: value.code,
    message: value.message,
    ...(value.stage ? { stage: value.stage } : {}),
    ...(value.reason ? { reason: value.reason } : {}),
    ...(value.http_status !== undefined
      ? { httpStatus: value.http_status }
      : {}),
  };
}

export function operatorLoginMetadata(code) {
  if (!LOGIN_CODES.has(code)) return undefined;
  return {
    required: true,
    prompts: 1,
    shared_single_prompt: true,
    terminal: "lenovo",
    interactive: true,
    two_factor_terminal: "lenovo",
    login_data_via_queue: false,
  };
}

function modeFlag(mode) {
  if (mode === "bridge") return ["--mode", "bridge"];
  if (mode === "lenovo-local") return ["--mode", "lenovo-local"];
  return [];
}

export function authCheckArgv(mode) {
  return ["auth-check", ...modeFlag(mode)];
}

export function safeReadArgv(mode, issueKey) {
  return [
    "read-fields",
    "--issue",
    issueKey,
    "--fields",
    "summary,status",
    ...modeFlag(mode),
  ];
}

function operatorLoginAction() {
  return {
    kind: "operator",
    action: "login",
    where: "lenovo",
    interactive: true,
    terminal: "lenovo",
    two_factor_terminal: "lenovo",
    shared_single_prompt: true,
    login_data_via_queue: false,
    argv: ["auth-login", "--mode", "lenovo-local"],
    reason:
      "Operator runs managed Jira login locally on Lenovo; 2FA is entered only in the Lenovo terminal.",
  };
}

export function localOperatorRecoveryAction(context = {}) {
  const standby =
    context.standby && typeof context.standby === "object"
      ? context.standby
      : {};
  const authorized = standby.authorized_mechanism === true;
  return {
    kind: "local_operator_step",
    action: "recover_standby",
    where: "lenovo",
    interactive: true,
    authorized_mechanism: authorized ? "available" : "none",
    blocked: !authorized,
    ...(authorized
      ? {}
      : { blocker: "NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM" }),
    local_step:
      "On Lenovo, in an interactive operator session, use the pre-authorized local standby recovery mechanism; never start it from Dell, the signed queue, a worker job, or a scheduler.",
    forbidden_origins: ["dell", "queue", "worker_job", "scheduler"],
    reason:
      "Restore the Lenovo-local standby broker for the current worker epoch; never create a second broker or change the profile.",
  };
}

function waitAction() {
  return {
    kind: "wait",
    action: "let_current_operation_finish",
    reason:
      "Another authentication or session operation is active; let it finish before retrying.",
    parallel_login: false,
  };
}

function fetchAction(context) {
  if (!context.jobId || context.fetchable === false) return null;
  return {
    kind: "fetch",
    job_id: context.jobId,
    ...(context.fetchArgv ? { argv: context.fetchArgv } : {}),
    resubmit: false,
    reason:
      "Re-read the original job by its job_id; never submit the request again.",
  };
}

function statusAction(opId) {
  return {
    kind: "status",
    argv: ["status", "--op-id", opId],
    reason: "Inspect the original operation state with the original op-id.",
  };
}

function resumeAction(opId) {
  return {
    kind: "resume",
    argv: ["resume", "--op-id", opId],
    reason:
      "Reconcile the original operation with the original op-id without replaying the write.",
  };
}

function dedupeActions(actions) {
  const seen = new Set();
  const out = [];
  for (const action of actions) {
    if (!action) continue;
    const key = JSON.stringify(action);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(action);
  }
  return out;
}

// All returned actions are safe: no credentials, no raw URLs, no write replay
// and no new confirmation for an uncertain write.
export function nextActionsFor(code, context = {}) {
  const mode = context.mode;
  const opId = context.opId ?? null;
  const issueKey = context.issueKey ?? null;
  const actions = [];
  const addAuthCheck = () =>
    actions.push({
      kind: "auth_check",
      argv: authCheckArgv(mode),
      reason: "Verify the managed session with a safe read before continuing.",
    });
  const addSafeRead = () => {
    if (issueKey)
      actions.push({
        kind: "read",
        argv: safeReadArgv(mode, issueKey),
        reason: "Repeat the interrupted safe read after session verification.",
      });
  };
  const addOperator = (action) =>
    actions.push({
      kind: "operator",
      ...action,
    });

  if (LOGIN_CODES.has(code)) {
    actions.push(operatorLoginAction());
    addAuthCheck();
    addSafeRead();
  } else if (code === "AUTH_BUSY") {
    actions.push(waitAction());
    addAuthCheck();
    addSafeRead();
  } else if (RECOVERY_CODES.has(code)) {
    actions.push(localOperatorRecoveryAction(context));
    addAuthCheck();
    addSafeRead();
  } else if (code === "NETWORK_UNAVAILABLE") {
    addOperator({
      action: "check_route",
      where: mode === "bridge" ? "dell_lenovo_route" : "lenovo",
      reason:
        "Restore network or signed bridge connectivity, then verify the session and repeat only the safe read.",
    });
    addAuthCheck();
    addSafeRead();
  } else if (code === "TIMEOUT") {
    const fetch = fetchAction(context);
    if (fetch) actions.push(fetch);
    else
      addOperator({
        action: "inspect_timeout",
        where: mode === "bridge" ? "dell" : "lenovo",
        ...(context.jobId ? { job_id: context.jobId, resubmit: false } : {}),
        reason:
          "The operation timed out; inspect the original operation without resubmitting it.",
      });
    if (opId) {
      actions.push(statusAction(opId), resumeAction(opId));
    }
  } else if (code === "ROUTE_UNAVAILABLE") {
    addOperator({
      action: "configure_route",
      where: "dell",
      reason:
        "Configure or repair the signed bridge route settings, then rerun the diagnostic.",
    });
  } else if (code === "LOCAL_UNAVAILABLE") {
    addOperator({
      action: "check_local_profile",
      where: "lenovo",
      reason:
        "On Lenovo, check the local worker identity and protected session directory, then retry after any login cooldown; never send profile or login data through the queue.",
    });
    addAuthCheck();
    addSafeRead();
  } else if (code === "AUTH_CONFIG") {
    addOperator({
      action: "configure_auth",
      where: "lenovo",
      reason:
        "Repair the approved managed-auth profile locally on Lenovo; never send profile input through the queue.",
    });
  } else if (code === "INCOMPLETE_RESULT") {
    addOperator({
      action: "inspect_incomplete_read",
      where: mode === "bridge" ? "dell_lenovo_route" : "lenovo",
      reason:
        "Inspect the incomplete safe read before repeating only that read.",
    });
    addAuthCheck();
  } else if (code === "UNKNOWN") {
    addOperator({
      action: "inspect",
      where: mode === "bridge" ? "dell" : "lenovo",
      reason:
        "Inspect the typed diagnostic locally; never replay an uncertain write.",
    });
  } else if (context.definitionOnly === true) {
    actions.push(localOperatorRecoveryAction(context));
    addAuthCheck();
    addSafeRead();
  }

  if (opId) {
    actions.push(statusAction(opId), resumeAction(opId));
  }
  return dedupeActions(actions);
}

export function isLoginClassification(code) {
  return LOGIN_CODES.has(code);
}
