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
import {
  authSuccessProbe,
  bridgeModules,
  failureProbe,
  fetchBridgeProbe,
  probeFromError,
  readSuccessProbe,
  submitBridgeProbe,
  validAuthReceipt,
} from "./t-jira-probes-results.mjs";

const DEFAULT_ISSUE_KEY = "LEL-1";
const SAFE_READ_FIELDS = "summary,status";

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
