import { createTokenProvider } from "./jira_protocol/dp-token.mjs";

const ORIGIN = "https://jira3.tcsbank.ru";
const HINT =
  "On Lenovo, authenticate the Spirit profile with dp auth login so it can print a DevPlatform token. Jira HTTP requests are made by this client with that Bearer token. Never relay credentials through Dell or the queue. Recover an existing write with the original --op-id; never repeat an uncertain write.";

export class JiraSessionError extends Error {
  constructor(code, message, hint = HINT, status) {
    super(message);
    this.name = "JiraSessionError";
    this.code = code;
    this.hint = hint;
    if (status !== undefined) this.status = status;
  }
}

function isLoopbackOrigin(value) {
  try {
    const url = new URL(value);
    return (
      ["http:", "https:"].includes(url.protocol) &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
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

// One HTTP executor. Production obtains only a DevPlatform access token from
// the Spirit CLI and keeps the pinned jira3 origin. Synthetic loopback fixture
// mode never resolves dp and never reads a real credential.
export function jiraTransportOptions({
  env = process.env,
  tokenProvider,
  resolveExecutable,
  run,
} = {}) {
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
  return {
    origin: ORIGIN,
    tokenProvider:
      tokenProvider ??
      createTokenProvider({ env, resolveExecutable, run }),
  };
}
