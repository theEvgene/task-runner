import { createHash } from "node:crypto";
import { JiraSessionError } from "./t-jira-session.mjs";

// One executor remains: this client's HTTP protocol with a DevPlatform Bearer
// token. Plans journal a distinct executor identity and a derived confirmation
// digest, so a historical plan or digest from the retired cookie/plugin routes
// can never be confirmed against the Bearer transport.
export const JIRA_EXECUTOR = "bearer";

export function bindExecutorPlan(id, record) {
  if (!record || record.kind === "noop") return record;
  const confirmation = createHash("sha256")
    .update(
      JSON.stringify({
        id,
        executor: JIRA_EXECUTOR,
        instance: "jira3",
        confirmation: record.confirmation,
      })
    )
    .digest("hex");
  return {
    ...record,
    executor: JIRA_EXECUTOR,
    operationConfirmation: record.confirmation,
    confirmation,
  };
}

export function assertPlanExecutor(plan) {
  if (!plan || plan.kind === "noop") return;
  // Historical plans carry no executor (cookie HTTP) or "spirit" (Jira plugin).
  // Both are refused before any dispatch; they are never replayed here.
  if (plan.executor === JIRA_EXECUTOR) return;
  throw new JiraSessionError(
    "JIRA_EXECUTOR_MISMATCH",
    "Operation was planned under a retired Jira executor",
    "Read status with the original operation ID. A historical or plugin-era plan is never confirmed or replayed through the Bearer transport; re-plan the operation only after verifying the original outcome, and never repeat an uncertain write."
  );
}
