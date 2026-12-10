import { createTokenProvider } from "./jira_protocol/dp-token.mjs";
import { JiraSessionError, ManagedAuthError } from "./t-jira-auth-core.mjs";
import { selectJiraExecutor } from "./t-jira-executor.mjs";
export { JiraSessionError };

const ORIGIN = "https://jira3.tcsbank.ru";
function isLoopbackOrigin(value) {
  try {
    const url = new URL(value);
    return (
      ["http:", "https:"].includes(url.protocol) &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) &&
      !url.username && !url.password
    );
  } catch {
    return false;
  }
}

function fixtureToken(env) {
  const token = env.JIRA_TEST_TOKEN;
  if (typeof token !== "string" || !token)
    throw new JiraSessionError(
      "JIRA_TEST_TOKEN_MISSING",
      "Loopback fixture mode requires JIRA_TEST_TOKEN",
      "Fixture mode is synthetic-only; it never reads a real credential."
    );
  if (token.length > 65_536 || !/^[\x21-\x7e]+$/.test(token))
    throw new JiraSessionError(
      "JIRA_TEST_TOKEN_INVALID",
      "Invalid loopback fixture token"
    );
  return token;
}

// One HTTP transport, with one explicitly selected credential source.
// The managed provider is supplied by the existing Lenovo composition root.
// Synthetic loopback mode never resolves dp or opens the local auth broker.
export function jiraTransportOptions({
  env = process.env,
  tokenProvider,
  resolveExecutable,
  run,
  managed,
} = {}) {
  const mode = selectJiraExecutor(env);
  const test = env.JIRA_PROTOCOL_TEST_MODE === "1";
  if (test) {
    if (!isLoopbackOrigin(env.JIRA_BASE_URL))
      throw new JiraSessionError(
        "JIRA_SESSION_TEST_ORIGIN",
        "Jira fixture mode requires an explicit HTTP(S) loopback origin",
        "Use synthetic fixture credentials with a loopback JIRA_BASE_URL."
      );
    return {
      origin: env.JIRA_BASE_URL,
      token: fixtureToken(env),
      allowTestOrigin: true,
    };
  }
  const configured = env.JIRA_BASE_URL ?? ORIGIN;
  if (configured !== ORIGIN)
    throw new JiraSessionError(
      "JIRA_SESSION_ORIGIN",
      "Jira commands must use the pinned https://jira3.tcsbank.ru origin",
      "Remove a JIRA_BASE_URL override; only the canonical corporate Jira origin is supported."
    );
  if (mode === "managed") {
    if (typeof managed !== "function")
      throw new ManagedAuthError("JIRA_AUTH_CONFIG", "Managed HTTP provider is not configured");
    return managed(env);
  }
  if (mode === "manual") {
    const cookie = env.T_JIRA_LEGACY_SESSION_COOKIE;
    if (typeof cookie !== "string" || !cookie)
      throw new JiraSessionError("JIRA_SESSION_MISSING", "Explicit manual mode requires a provisioned Lenovo session");
    if (cookie.length > 65536 || !/^[\x20-\x7e]+$/.test(cookie) || !/^[^=;\s]+\s*=/.test(cookie))
      throw new JiraSessionError("JIRA_SESSION_INVALID", "Invalid legacy Jira session value");
    return { origin: ORIGIN, cookie, atlToken: env.T_JIRA_LEGACY_ATL_TOKEN };
  }
  return {
    origin: ORIGIN,
    tokenProvider:
      tokenProvider ??
      createTokenProvider({ env, resolveExecutable, run }),
  };
}
