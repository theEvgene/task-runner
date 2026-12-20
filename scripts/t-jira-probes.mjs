// Managed Jira diagnostic probes for doctor, readiness and recover-session.
// Every probe is a real read-only check through the configured managed route or
// local managed profile. Bridge probes call the signed bridge helper directly
// and never write Dell bridge state, operation state, profile state or logs for
// a recovery plan. Output carries only allowlisted diagnostics and safe ordered
// next actions; raw provider/bridge/network messages never leave this module.
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { managedManager } from "./t-jira-auth-local.mjs";
import { managedTransport } from "./t-jira-auth-auto.mjs";
import { readCompactFields } from "./jira_protocol/read-fields.mjs";
import {
  DIAGNOSTIC_MESSAGES,
  classifyDiagnostic,
  errorFromDiagnostic,
  nextActionsFor,
  operatorLoginMetadata,
} from "./t-jira-diagnostics.mjs";

const DEFAULT_ISSUE_KEY = "LEL-1";
const SAFE_READ_FIELDS = "summary,status";
const BRIDGE_WAIT_CODES = new Set([
  "bridge_wait_timeout",
  "BRIDGE_WAIT_TIMEOUT",
]);

export const RECOVERY_PLAN_SCHEMA = "t-jira-recover-plan/1";
export const DIAGNOSTIC_SCHEMA = "t-jira-diagnostic/1";

export const FORBIDDEN_RECOVERY_ACTIONS = Object.freeze([
  "start_standby_from_dell",
  "start_standby_from_queue",
  "start_standby_in_worker_job",
  "start_standby_via_scheduler",
  "create_second_broker",
  "modify_auth_profile",
  "send_login_data_via_queue",
  "resubmit_original_job",
  "replay_uncertain_write",
]);

function safeCode(value) {
  return typeof value === "string" && /^[A-Za-z0-9_]{1,64}$/.test(value)
    ? value
    : undefined;
}

function diagnosticFromError(error) {
  return classifyDiagnostic({
    code: error?.code ?? "UNKNOWN",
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

function failureProbe(step, command, diagnostic, extra = {}) {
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

function probeFromError(step, command, error, extra = {}) {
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

function validAuthReceipt(receipt) {
  return (
    receipt?.ok === true &&
    receipt.outcome === "authenticated" &&
    receipt.verified === true &&
    Number.isSafeInteger(receipt.expiresAt) &&
    receipt.expiresAt > 1000000000000
  );
}

function authSuccessProbe(step, jobId, receipt) {
  return successProbe(step, "auth-check", "AUTHENTICATED", {
    verified: true,
    expiresAt: receipt.expiresAt,
    ...(jobId ? { job_id: jobId } : {}),
  });
}

function readSuccessProbe(step, issueKey, jobId) {
  return successProbe(step, "read-fields", "READ_OK", {
    issue: issueKey,
    comprehensive: true,
    ...(jobId ? { job_id: jobId } : {}),
  });
}

function evaluatePayload({
  step,
  jobId,
  payload,
  expect,
  issueKey,
}) {
  const common = jobId ? { job_id: jobId } : {};
  if (!payload || typeof payload !== "object") {
    return failureProbe(step, "payload", {
      ...classifyDiagnostic({ code: "INCOMPLETE_RESULT" }),
    }, common);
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
      exit_code: Number.isInteger(payload.exit_code)
        ? payload.exit_code
        : null,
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
        typeof receipt.key === "string" && /^[A-Z][A-Z0-9_]+-\d+$/.test(receipt.key)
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

function evaluateBridgeResponse({
  step,
  jobId,
  response,
  expect,
  issueKey,
}) {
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

async function bridgeModules() {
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

function submitBridgeProbe({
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

function fetchBridgeProbe({ cfg, env, jobId, issueKey, mods }) {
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

function evaluateLocalAuthReceipt(receipt, jobId) {
  if (!validAuthReceipt(receipt)) {
    return failureProbe(
      "auth_check",
      "auth-check",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" })
    );
  }
  return authSuccessProbe("auth_check", jobId, receipt);
}

function evaluateLocalReadReceipt(receipt, issueKey) {
  const valid =
    receipt &&
    typeof receipt === "object" &&
    receipt.ok !== false &&
    receipt.error === undefined &&
    receipt.completeness?.comprehensive === true &&
    receipt.key === issueKey;
  if (!valid) {
    return failureProbe(
      "safe_read",
      "read-fields",
      classifyDiagnostic({ code: "INCOMPLETE_RESULT" })
    );
  }
  return readSuccessProbe("safe_read", issueKey, null);
}

async function probeLocalAuth(manager) {
  try {
    const receipt = await manager.check();
    return evaluateLocalAuthReceipt(receipt, null);
  } catch (error) {
    return probeFromError("auth_check", "auth-check", error);
  }
}

async function probeLocalRead(manager, issueKey) {
  try {
    // This wrapper never auto-logs in or retries a mutation. It only asks the
    // real managed transport to perform one safe read with the current session.
    const readOnlyManager = {
      automatic: false,
      options: () => manager.options(),
    };
    const transport = await managedTransport(readOnlyManager, true);
    const receipt = await readCompactFields(transport, {
      issueKey,
      fields: SAFE_READ_FIELDS,
    });
    return evaluateLocalReadReceipt(receipt, issueKey);
  } catch (error) {
    return probeFromError("safe_read", "read-fields", error);
  }
}

function normalizeStandby(raw, source) {
  const definitionReady = raw?.definition_ready === true;
  const processPresent = raw?.process_present === true;
  return {
    schema: "t-jira-standby-probe/1",
    source,
    definition_ready: definitionReady,
    process_present: processPresent,
    definition_only: definitionReady && !processPresent,
    serving: "unverified",
    proof_of_serving: false,
    authorized_mechanism: raw?.authorized_mechanism === true,
  };
}

function readOnlyStandbyTaskProbe() {
  const result = spawnSync(
    "schtasks.exe",
    [
      "/Query",
      "/TN",
      "task-runner-jira-standby",
      "/FO",
      "LIST",
      "/V",
    ],
    {
      encoding: "utf8",
      timeout: 5000,
      windowsHide: true,
    }
  );
  if (result.error || result.status !== 0)
    return normalizeStandby(
      { definition_ready: false, process_present: false },
      "read_only_task_query"
    );
  const text = String(result.stdout ?? "");
  const running = /\bRunning\b|Выполняется/i.test(text);
  const ready = /\bReady\b|Готово/i.test(text);
  return normalizeStandby(
    {
      definition_ready: ready || running,
      process_present: running,
      authorized_mechanism: false,
    },
    "read_only_task_query"
  );
}

export function probeStandby({ mode, env = process.env } = {}) {
  const fixture = String(env.T_JIRA_STANDBY_PROBE_FILE ?? "").trim();
  if (fixture) {
    try {
      const raw = JSON.parse(readFileSync(fixture, "utf8"));
      return normalizeStandby(raw, "fixture");
    } catch {
      return {
        ...normalizeStandby({}, "fixture_unreadable"),
        probe_error: "STANDBY_PROBE_UNREADABLE",
      };
    }
  }
  if (
    mode !== "lenovo-local" ||
    env.JIRA_PROTOCOL_TEST_MODE === "1" ||
    process.platform !== "win32"
  )
    return null;
  return readOnlyStandbyTaskProbe();
}

async function collectProbes({ mode, issueKey, jobId, env }) {
  const probes = [];
  if (mode === "bridge") {
    let mods;
    let cfg;
    try {
      mods = await bridgeModules();
      cfg = mods.loadBridgeConfig({ env });
    } catch (error) {
      probes.push(probeFromError("binding", "route", error));
      return probes;
    }
    probes.push({
      step: "binding",
      command: "route",
      ok: true,
      classification: "OK",
      message: "Configured managed Jira route is available",
      route: "bridge",
    });
    if (jobId) {
      probes.push(
        fetchBridgeProbe({ cfg, env, jobId, issueKey, mods })
      );
      return probes;
    }
    const auth = submitBridgeProbe({
      step: "auth_check",
      command: "auth-check",
      argv: ["auth-check"],
      expect: "auth_check",
      cfg,
      env,
      mods,
    });
    probes.push(auth);
    if (auth.ok) {
      probes.push(
        submitBridgeProbe({
          step: "safe_read",
          command: "read-fields",
          argv: [
            "read-fields",
            "--issue",
            issueKey,
            "--fields",
            SAFE_READ_FIELDS,
          ],
          expect: "read",
          cfg,
          env,
          mods,
          issueKey,
        })
      );
    }
    return probes;
  }
  if (mode === "lenovo-local") {
    let manager;
    try {
      manager = managedManager(env);
    } catch (error) {
      probes.push(probeFromError("binding", "route", error));
      return probes;
    }
    probes.push({
      step: "binding",
      command: "route",
      ok: true,
      classification: "OK",
      message: "Local managed Jira profile configuration is available",
      route: "lenovo-local",
    });
    const auth = await probeLocalAuth(manager);
    probes.push(auth);
    if (auth.ok) probes.push(await probeLocalRead(manager, issueKey));
    return probes;
  }
  probes.push(
    failureProbe(
      "binding",
      "route",
      classifyDiagnostic({ code: "ROUTE_UNAVAILABLE" })
    )
  );
  return probes;
}

function summarizeProbes(probes) {
  const failure = probes.find((probe) => probe.ok !== true);
  if (failure)
    return {
      probes,
      classification: failure.classification,
      message:
        DIAGNOSTIC_MESSAGES[failure.classification] ??
        DIAGNOSTIC_MESSAGES.UNKNOWN,
      failure,
    };
  return {
    probes,
    classification: "OK",
    message: DIAGNOSTIC_MESSAGES.OK,
    failure: null,
  };
}

function buildFetchArgv({ command, issueKey, opId, jobId }) {
  const argv = [command];
  if (command === "recover-session") {
    argv.push("--plan");
    if (opId) argv.push("--op-id", opId);
  }
  if (issueKey) argv.push("--issue", issueKey);
  argv.push("--mode", "bridge", "--job-id", jobId);
  return argv;
}

function nextActionContext({
  command,
  mode,
  issueKey,
  opId,
  standby,
  probes,
  failure,
}) {
  const jobIds = probes
    .map((probe) => probe.job_id)
    .filter((value) => typeof value === "string");
  const jobId = jobIds.length ? jobIds[jobIds.length - 1] : null;
  const fetchable = failure?.fetchable !== false;
  return {
    context: {
      mode,
      issueKey,
      opId,
      standby,
      jobId,
      fetchable,
      fetchArgv: jobId
        ? buildFetchArgv({ command, issueKey, opId, jobId })
        : undefined,
      definitionOnly: standby?.definition_only === true,
    },
    jobId,
    jobIds,
  };
}

function failureError(classification, failure) {
  const diagnostic = classifyDiagnostic({
    code: classification,
    stage: failure?.stage,
    reason: failure?.reason,
    httpStatus: failure?.http_status,
  });
  return errorFromDiagnostic({
    ...diagnostic,
    code: classification,
    message:
      DIAGNOSTIC_MESSAGES[classification] ??
      DIAGNOSTIC_MESSAGES[failure?.classification] ??
      DIAGNOSTIC_MESSAGES.UNKNOWN,
  });
}

async function runDiagnosticBase({
  command,
  mode,
  issueKey = DEFAULT_ISSUE_KEY,
  opId = null,
  jobId = null,
  env = process.env,
}) {
  const probes = await collectProbes({
    mode,
    issueKey: issueKey || DEFAULT_ISSUE_KEY,
    jobId,
    env,
  });
  const summary = summarizeProbes(probes);
  const standby = probeStandby({ mode, env });
  let classification = summary.classification;
  let failure = summary.failure;
  let standbyStatus = null;

  if (
    classification === "OK" &&
    (command === "readiness" || command === "recover-session") &&
    standby
  ) {
    if (standby.definition_only) {
      classification = "BROKER_NOT_RUNNING";
      failure = { classification: "BROKER_NOT_RUNNING" };
      standbyStatus = "definition_only";
    } else if (!standby.definition_ready && !standby.process_present) {
      classification = "BROKER_NOT_RUNNING";
      failure = { classification: "BROKER_NOT_RUNNING" };
      standbyStatus = "broker_absent";
    }
  }

  const { context, jobId: activeJobId, jobIds } = nextActionContext({
    command,
    mode,
    issueKey: issueKey || DEFAULT_ISSUE_KEY,
    opId,
    standby,
    probes,
    failure,
  });
  const nextActions =
    classification === "OK" && !opId
      ? []
      : nextActionsFor(classification, context);
  return {
    mode,
    issueKey: issueKey || DEFAULT_ISSUE_KEY,
    opId,
    probes,
    standby,
    classification,
    message:
      classification === "OK" || failure?.classification === classification
        ? DIAGNOSTIC_MESSAGES[classification] ?? DIAGNOSTIC_MESSAGES.UNKNOWN
        : summary.message,
    failure,
    standbyStatus,
    context,
    jobId: activeJobId,
    jobIds,
    nextActions,
  };
}

function operatorPrompt(classification) {
  const metadata = operatorLoginMetadata(classification);
  return metadata
    ? {
        ...metadata,
        ...(classification === "AUTH_INTERACTION_REQUIRED"
          ? { interaction: "otp_or_login" }
          : {}),
      }
    : null;
}

export async function runDiagnosticCommand({
  command,
  mode,
  issueKey,
  opId,
  jobId,
  env = process.env,
}) {
  const base = await runDiagnosticBase({
    command,
    mode,
    issueKey,
    opId: command === "recover-session" ? opId : null,
    jobId,
    env,
  });

  if (command === "doctor" || command === "readiness") {
    const isReadiness = command === "readiness";
    let ready = true;
    let status = "ready";
    let message =
      base.classification === "OK"
        ? "Managed Jira session verified and safe read completed"
        : base.message;
    if (base.classification !== "OK") {
      ready = false;
      status =
        base.standbyStatus ??
        (base.classification === "AUTH_EXPIRED" ||
        base.classification === "AUTH_INTERACTION_REQUIRED"
          ? "login_required"
          : "not_ready");
      message = base.message;
    } else if (isReadiness) {
      message = "Managed Jira session is ready";
    }
    const prompt = operatorPrompt(base.classification);
    const result = {
      schema: DIAGNOSTIC_SCHEMA,
      ok: isReadiness ? ready : base.classification === "OK",
      command,
      mode: base.mode,
      route: base.mode,
      classification: base.classification,
      message,
      ...(base.classification !== "OK"
        ? { error: failureError(base.classification, base.failure) }
        : {}),
      probes: base.probes,
      ...(base.standby ? { standby: base.standby } : {}),
      ...(prompt ? { operator_login: prompt } : {}),
      ...(base.jobId ? { job_id: base.jobId } : {}),
      ...(isReadiness ? { ready, status } : {}),
      next_actions: base.nextActions,
      ...(isReadiness && base.standbyStatus
        ? { standby_status: base.standbyStatus }
        : {}),
    };
    return result;
  }

  if (command === "recover-session") {
    const prompt = operatorPrompt(base.classification);
    const steps = base.nextActions.map((action, index) => ({
      order: index + 1,
      ...action,
    }));
    const blockers = [
      ...new Set(
        base.nextActions
          .map((action) => action.blocker)
          .filter((value) => typeof value === "string")
      ),
    ];
    let message =
      base.classification === "OK"
        ? steps.length
          ? "Managed Jira session is verified; reconcile the original operation with the original op-id"
          : "Managed Jira session is healthy; no recovery actions are required"
        : base.message;
    return {
      schema: RECOVERY_PLAN_SCHEMA,
      ok: true,
      command: "recover-session",
      mode: base.mode,
      route: base.mode,
      plan_only: true,
      state_changed: false,
      recovery_executed: false,
      classification: base.classification,
      message,
      ...(base.classification !== "OK"
        ? { error: failureError(base.classification, base.failure) }
        : {}),
      probes: base.probes,
      ...(base.standby ? { standby: base.standby } : {}),
      ...(prompt ? { operator_login: prompt } : {}),
      ...(base.jobId ? { job_id: base.jobId } : {}),
      steps,
      next_actions: base.nextActions,
      blockers,
      forbidden_actions: [...FORBIDDEN_RECOVERY_ACTIONS],
    };
  }

  throw new Error("Unsupported diagnostic command");
}
