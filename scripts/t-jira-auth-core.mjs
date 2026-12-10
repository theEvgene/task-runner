// Session lifecycle, independent of the CLI, browser automation and host storage.
import { randomUUID } from "node:crypto";
const HINT = "Run auth-login locally on Lenovo with the approved ID Hub provider; never send credentials through Dell. For unknown writes, status/resume the original op-id.";
const OPERATOR_GUIDANCE = {
  JIRA_AUTH_CONFIG: "Check the Lenovo managed-auth profile and local file setup in docs/t-jira-auth.md.",
  JIRA_AUTH_BUSY: "Wait for the Lenovo operator's active auth command. If the lock was abandoned, inspect it locally before retrying.",
  JIRA_AUTH_LOCAL_UNAVAILABLE: "Verify the Lenovo worker identity and local memory broker before retrying auth-check.",
  JIRA_AUTH_LOGIN_FAILED: "Inspect the approved login flow with the Lenovo operator before retrying auth-login.",
  JIRA_AUTH_PROVIDER_RESULT: "Have the Lenovo operator verify the approved provider's result contract.",
  JIRA_AUTH_WORKER_CHANGED: "Verify the Lenovo worker is stable, then run auth-login locally.",
};
const ORIGIN = "https://jira3.tcsbank.ru";
export const MAX_SESSION_MS = 8 * 60 * 60 * 1000;
const LEGACY_HINT = "On Lenovo, restore the explicitly provisioned legacy Jira session for unmigrated operations. Never relay credentials through Dell or the queue. Recover existing writes with the original --op-id.";
export class JiraSessionError extends Error {
  constructor(code, message, hint = LEGACY_HINT, status) {
    super(message); this.name = "JiraSessionError"; this.code = code; this.hint = hint;
    if (status !== undefined) this.status = status;
  }
}
export class ManagedAuthError extends JiraSessionError {
  constructor(code = "JIRA_AUTH_REQUIRED", message = "Managed Jira login required") {
    super(code, message, OPERATOR_GUIDANCE[code] ?? HINT);
  }
}
const fail = (code, message) => { throw new ManagedAuthError(code, message); };
export function sessionValues(value) {
  if (!value || typeof value.cookie !== "string" || value.cookie.length > 65536 ||
      !/^[\x20-\x7e]+$/.test(value.cookie) || !/^[^=;\s]+\s*=/.test(value.cookie) ||
      (value.atlToken !== undefined && (typeof value.atlToken !== "string" ||
        !/^[\x21-\x7e]{1,2048}$/.test(value.atlToken))))
    fail("JIRA_AUTH_PROVIDER_RESULT", "Login provider returned an invalid session");
  return { cookie: value.cookie, ...(value.atlToken === undefined ? {} : { atlToken: value.atlToken }) };
}
export function loginResponse(response, requestUrl, loginPages) {
  if (response.status === 401) return true;
  let candidate;
  try {
    const location = response.headers.get("location");
    if ([301, 302, 303, 307, 308].includes(response.status) && location)
      candidate = new URL(location, requestUrl);
    else if (response.url) candidate = new URL(response.url);
  } catch { return false; }
  return !!candidate && loginPages.includes(candidate.origin + candidate.pathname);
}
export function createSessionManager({ vault, epoch, binding, account, provider, verify,
  loginPages = [], now = Date.now, fetchImpl = globalThis.fetch }) {
  function record() {
    const current = epoch();
    const saved = vault.load();
    if (!saved || typeof saved.id !== "string" || saved.binding !== binding || saved.epoch !== current ||
        !Number.isSafeInteger(saved.expiresAt) || saved.expiresAt <= now()) fail();
    return saved;
  }
  function options(value) {
    let rejected = false;
    return { origin: ORIGIN, ...sessionValues(value), fetchImpl: async (url, opts) => {
      if (rejected || (value.id && record().id !== value.id)) fail();
      let target;
      try { target = new URL(url); } catch { fail("JIRA_AUTH_CONFIG", "Managed HTTP request must stay on Jira origin"); }
      if (target.origin !== ORIGIN || target.username || target.password) fail("JIRA_AUTH_CONFIG", "Managed HTTP request must stay on Jira origin");
      const response = await fetchImpl(target, { ...opts, redirect: "manual" });
      if (loginResponse(response, url, loginPages)) {
        rejected = true;
        if (value.id && vault.invalidate) { try { vault.invalidate(value.id); } catch { /* Do not hide the auth failure. */ } }
        fail();
      }
      return response;
    } };
  }
  async function prove(value) {
    try {
      if (await verify(options(value), account) !== true) fail();
    } catch { fail("JIRA_AUTH_REQUIRED", "Jira account/session verification failed"); }
  }
  return {
    options() { return options(record()); },
    async login() {
      return vault.exclusive(async () => {
        const initial = epoch();
        let received;
        try { received = await provider(); }
        catch { fail("JIRA_AUTH_LOGIN_FAILED", "Local login did not complete"); }
        const value = sessionValues(received);
        await prove(value);
        if (epoch() !== initial) fail("JIRA_AUTH_WORKER_CHANGED", "Worker changed during login");
        if (received.expiresAt !== undefined && !Number.isSafeInteger(received.expiresAt)) fail("JIRA_AUTH_PROVIDER_RESULT", "Login provider returned an invalid expiry");
        const expiresAt = Math.min(now() + MAX_SESSION_MS, received.expiresAt ?? Infinity);
        if (!Number.isSafeInteger(expiresAt) || expiresAt <= now()) fail();
        const id = randomUUID();
        await vault.save({ ...value, id, epoch: initial, binding, expiresAt });
        if (record().id !== id) fail("JIRA_AUTH_LOCAL_UNAVAILABLE", "Stored session could not be verified");
        return { ok: true, outcome: "authenticated", verified: true, expiresAt };
      });
    },
    async check() {
      const saved = record();
      await prove(saved);
      if (epoch() !== saved.epoch) fail();
      return { ok: true, outcome: "authenticated", verified: true, expiresAt: saved.expiresAt };
    },
    async close() {
      return vault.exclusive(async () => {
        await vault.clear();
        return { ok: true, outcome: "closed", verified: false };
      });
    },
  };
}

// Next actions never contain a password, OTP, session value or replay command.
export function managedAuthActions(error, opId) {
  if (error.code === "JIRA_AUTH_REQUIRED") return loginActions(opId);
  const operator = { kind: "operator", reason: error.hint };
  return opId ? [{ kind: "status", argv: ["status", "--op-id", opId] }, operator] : [operator];
}

export function loginActions(opId) {
  const login = { kind: "operator", argv: ["auth-login", "--mode", "lenovo-local"] };
  return opId ? [{ kind: "status", argv: ["status", "--op-id", opId] }, login,
    { kind: "resume", argv: ["resume", "--op-id", opId] }] : [login];
}

export function managedWriteReceipt(result, transport, opId) {
  if (!transport.authRequired || result.state === "Completed") return result;
  return {
    ...result,
    error: { code: "JIRA_AUTH_REQUIRED", message: "Managed Jira login required; inspect original operation" },
    next_actions: loginActions(opId),
  };
}
