import { createHash } from "node:crypto";
import { JiraSessionError } from "./t-jira-session.mjs";
import { SpiritOperationExecutor, unavailable } from "./jira_protocol/spirit-operations.mjs";

export function selectedJiraExecutor(env = process.env) {
  if (env.JIRA_PROTOCOL_TEST_MODE === "1") return "fixture";
  const selected = env.T_JIRA_EXECUTOR ?? env.T_JIRA_READ_EXECUTOR ?? "spirit";
  if (!["spirit", "legacy"].includes(selected)
      || (env.T_JIRA_EXECUTOR && env.T_JIRA_READ_EXECUTOR && env.T_JIRA_EXECUTOR !== env.T_JIRA_READ_EXECUTOR))
    throw new JiraSessionError("JIRA_EXECUTOR_CONFIG", "Unsupported or conflicting Jira executor configuration",
      "Select spirit on Lenovo; legacy is an explicit compatibility route, not a fallback.");
  return selected;
}

export function createJiraExecutor(legacyFactory, { env = process.env, ...options } = {}) {
  const executor = selectedJiraExecutor(env);
  if (executor === "spirit") return new SpiritOperationExecutor({ env, ...options });
  return legacyFactory();
}

export function assertSpiritCapability(command, args, executor) {
  if (executor !== "spirit") return;
  if (command === "create-backlog-issue" || command === "flag" || command === "transition"
      || (command === "transition-to-status" && !/^[1-9]\d*$/.test(String(args.status))))
    throw unavailable("This operation needs an unverified Spirit board, compound-write or status-catalog capability; no write was attempted");
}

export function bindExecutorPlan(id, record, executor) {
  if (!executor || record.kind === "noop") return record;
  if (executor !== "spirit") return { ...record, executor };
  const confirmation = createHash("sha256").update(JSON.stringify({
    id, executor, instance: "jira3", confirmation: record.confirmation,
  })).digest("hex");
  return { ...record, executor, operationConfirmation: record.confirmation, confirmation };
}

export function assertPlanExecutor(plan, current) {
  if (!current || plan.kind === "noop") return;
  // Historical records predate the unified executor and were written by
  // the HTTP transport. Fixture-only records remain loopback-only.
  const recorded = plan.executor ?? (current === "fixture" ? "fixture" : "legacy");
  if (recorded !== current)
    throw new JiraSessionError("JIRA_EXECUTOR_MISMATCH", "Operation was planned under a different Jira executor",
      "Inspect status with the original operation ID. Recover only under its recorded Lenovo executor; never resubmit an unknown write.");
}
