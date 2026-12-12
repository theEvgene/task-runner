import { redactSecrets } from "./jira_protocol/protocol.mjs";

export function sanitizeLogReason(value) {
  let text = String(redactSecrets(String(value ?? "")))
    .replace(/[\r\n\t]+/g, " ")
    .trim();
  text = text.replace(/\\\\[^\s'",;)}\]]+/g, "[PATH]");
  text = text.replace(/[A-Za-z]:[\\/][^\s'",;)}\]]+/g, "[PATH]");
  text = text.replace(
    /(^|[\s'"=(])\/(?:[^\s'",;)}\]]+\/)+[^\s'",;)}\]]*/g,
    "$1[PATH]"
  );
  text = text.replace(/\bhttps?:\/\/[^\s'"]+/gi, "[URL]");
  text = text.replace(/(\{[^}]{40,}\}|\[[^\]]{40,}\])/g, "[BODY]");
  return (text.length > 200 ? `${text.slice(0, 197)}...` : text) || null;
}

export function classifyStateOutcome(command, result) {
  if (!result || typeof result !== "object") {
    return {
      exitCode: 1,
      state: null,
      errorCode: "RUNTIME_ERROR",
      errorReason: "Empty operation result",
    };
  }
  const state = typeof result.state === "string" ? result.state : null;
  if (result.error?.code === "JIRA_AUTH_REQUIRED")
    return {
      exitCode: 1,
      state,
      errorCode: "JIRA_AUTH_REQUIRED",
      errorReason: "Managed Jira login required",
    };
  if (state) {
    const okStates =
      command === "confirm"
        ? ["Completed"]
        : ["Completed", "AwaitingConfirmation"];
    if (okStates.includes(state))
      return { exitCode: 0, state, errorCode: null, errorReason: null };
    if (state === "MissingRequiredFields") {
      const ids = Array.isArray(result.model?.missingFields)
        ? result.model.missingFields.map((f) => f?.id).filter(Boolean)
        : [];
      return {
        exitCode: 1,
        state,
        errorCode: "MISSING_REQUIRED_FIELDS",
        errorReason: sanitizeLogReason(
          `Required Jira fields are missing${ids.length ? `: ${ids.join(", ")}` : ""}`
        ),
      };
    }
    if (state === "Stale")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_STALE",
        errorReason: sanitizeLogReason(
          result.message || "Operation plan is stale; create a new operation"
        ),
      };
    if (state === "Unknown" || state === "UnknownOutcome")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_UNKNOWN",
        errorReason: sanitizeLogReason(
          result.message ||
            "Operation outcome is unknown; inspect status or run resume"
        ),
      };
    if (state === "Failed")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_FAILED",
        errorReason: sanitizeLogReason(
          result.message || result.error || "Operation failed"
        ),
      };
    return {
      exitCode: 1,
      state,
      errorCode: "UNEXPECTED_STATE",
      errorReason: sanitizeLogReason(
        result.message || `Unexpected operation state: ${state}`
      ),
    };
  }
  if (command === "search") {
    const incomplete =
      Array.isArray(result.results) &&
      result.results.some((item) => !item?.completeness?.complete);
    return incomplete
      ? {
          exitCode: 6,
          state: null,
          errorCode: "INCOMPLETE_RESULT",
          errorReason: "One or more search terms returned incomplete results",
        }
      : { exitCode: 0, state: null, errorCode: null, errorReason: null };
  }
  if (result.completeness && result.completeness.comprehensive === false) {
    return {
      exitCode: 6,
      state: null,
      errorCode: "INCOMPLETE_RESULT",
      errorReason: "Result completeness is partial or truncated",
    };
  }
  return { exitCode: 0, state: null, errorCode: null, errorReason: null };
}
