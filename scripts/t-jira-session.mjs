const LEGACY_HINT = "The explicitly selected legacy compatibility route has no usable session. Use the original executor for recovery; new supported Spirit operations use the worker profile. Never relay credentials through Dell or the queue.";

export class JiraSessionError extends Error {
  constructor(code, message, hint = LEGACY_HINT, status) {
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
    return ["http:", "https:"].includes(url.protocol) &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  } catch {
    return false;
  }
}

// Only the explicitly selected legacy executor uses a session. No file discovery,
// no inherited fixture cookie in production, and no fallback from Spirit.
export function jiraSessionOptions({ env = process.env } = {}) {
  const test = env.JIRA_PROTOCOL_TEST_MODE === "1";
  if (test && !isLoopbackOrigin(env.JIRA_BASE_URL)) {
    throw new JiraSessionError("JIRA_SESSION_TEST_ORIGIN", "Jira fixture mode requires an explicit HTTP(S) loopback origin", "Use synthetic fixture credentials with a loopback JIRA_BASE_URL.");
  }
  const cookie = test ? env.JIRA_SESSION_COOKIE : env.T_JIRA_LEGACY_SESSION_COOKIE;
  const atlToken = test ? env.JIRA_ATL_TOKEN : env.T_JIRA_LEGACY_ATL_TOKEN;
  if (!test && !cookie) throw new JiraSessionError("JIRA_SESSION_MISSING", "Explicit legacy compatibility executor has no Lenovo session");
  if (!test && (typeof cookie !== "string" || cookie.length > 65536 || !/^[\x20-\x7e]+$/.test(cookie) || !/^[^=;\s]+\s*=/.test(cookie))) {
    throw new JiraSessionError("JIRA_SESSION_INVALID", "Invalid legacy Jira session value");
  }
  return { origin: env.JIRA_BASE_URL, cookie, atlToken, allowTestOrigin: test };
}
