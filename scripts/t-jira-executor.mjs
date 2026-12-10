import { createHash } from "node:crypto";
import { JiraSessionError } from "./t-jira-auth-core.mjs";

// One HTTP executor with explicit, pinned credential source. The existing
// Bearer digest format stays compatible; managed and manual use distinct IDs.
export const JIRA_EXECUTOR = "bearer";
const MODES = new Set([JIRA_EXECUTOR, "managed", "manual"]);

export function knownExecutor(value) {
  return MODES.has(value);
}

export function selectJiraExecutor(env = process.env) {
  // Explicit loopback fixtures must never inherit a production credential mode.
  if (env.JIRA_PROTOCOL_TEST_MODE === "1") return JIRA_EXECUTOR;
  const mode = env.T_JIRA_HTTP_AUTH ?? JIRA_EXECUTOR;
  if (!knownExecutor(mode))
    throw new JiraSessionError("JIRA_EXECUTOR_INVALID", "Unsupported Jira HTTP authentication mode",
      "On Lenovo set T_JIRA_HTTP_AUTH to bearer, managed or manual; see docs/t-jira.md.");
  if (env.T_JIRA_READ_EXECUTOR && (env.T_JIRA_READ_EXECUTOR !== "legacy" || mode === JIRA_EXECUTOR))
    throw new JiraSessionError("JIRA_EXECUTOR_MISMATCH", "Retired Jira read executor conflicts with the selected HTTP mode",
      "Remove T_JIRA_READ_EXECUTOR and explicitly select the intended Lenovo HTTP mode.");
  return mode;
}

export function bindExecutorPlan(id, record, executor = JIRA_EXECUTOR) {
  if (!record || record.kind === "noop") return record;
  if (!knownExecutor(executor)) throw new JiraSessionError("JIRA_EXECUTOR_INVALID", "Unsupported Jira executor");
  const confirmation = createHash("sha256")
    .update(
      JSON.stringify({
        id,
        executor,
        instance: "jira3",
        confirmation: record.confirmation,
      })
    )
    .digest("hex");
  return {
    ...record,
    executor,
    operationConfirmation: record.confirmation,
    confirmation,
  };
}

export function assertPlanExecutor(plan, executor = JIRA_EXECUTOR) {
  if (!plan || plan.kind === "noop") return;
  if (knownExecutor(plan.executor) && plan.executor === executor) return;
  throw new JiraSessionError(
    "JIRA_EXECUTOR_MISMATCH",
    "Operation was planned under a different or retired Jira executor",
    knownExecutor(plan.executor)
      ? "Restore the original T_JIRA_HTTP_AUTH mode on Lenovo; status and same-ID readback remain available."
      : "Read local status and reconcile the original outcome read-only. Never replay a historical or plugin-era write."
  );
}
