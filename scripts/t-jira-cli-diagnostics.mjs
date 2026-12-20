import { runDiagnosticCommand } from "./t-jira-probes.mjs";

export const LOCAL_DIAGNOSTIC_COMMANDS = new Set([
  "doctor",
  "readiness",
  "recover-session",
]);

export async function runLocalDiagnostic(
  command,
  mode,
  validated,
  jobId,
  emit
) {
  const result = await runDiagnosticCommand({
    command,
    mode,
    issueKey: validated.issueKey,
    opId: validated.opId,
    jobId,
    env: process.env,
  });
  emit(result);
  const failed =
    (command === "doctor" && result.ok !== true) ||
    (command === "readiness" && result.ready !== true);
  return {
    state: result.classification ?? null,
    jobId: result.job_id ?? null,
    ...(failed
      ? {
          exitCode: 1,
          errorCode: result.classification ?? "RUNTIME_ERROR",
          errorReason:
            result.message ?? "Diagnostic did not reach the ready state",
        }
      : {}),
  };
}
