// Session lifecycle, independent of the CLI, browser automation and host storage.
import { randomUUID } from "node:crypto";
import { recordTimingEvent } from "./t_jira/timings.mjs";
const HINT =
  "Run auth-login locally on Lenovo with the approved ID Hub provider; never send credentials through Dell. For unknown writes, status/resume the original op-id.";
const OPERATOR_GUIDANCE = {
  JIRA_AUTH_PAUSED:
    "Run auth-login locally on Lenovo to verify the binding and enable automatic login again.",
  JIRA_AUTH_CONFIG:
    "Check the Lenovo managed-auth profile and local file setup in docs/t-jira-auth.md.",
  JIRA_AUTH_BUSY:
    "Wait for the Lenovo operator's active auth command. If the lock was abandoned, inspect it locally before retrying.",
  JIRA_AUTH_LOCAL_UNAVAILABLE:
    "Check the Lenovo worker identity and protected session directory, then retry after any login cooldown.",
  JIRA_AUTH_LOGIN_FAILED:
    "Inspect the approved login flow with the Lenovo operator before retrying auth-login.",
  JIRA_AUTH_PROVIDER_RESULT:
    "Have the Lenovo operator verify the approved provider's result contract.",
  JIRA_AUTH_WORKER_CHANGED:
    "Verify the Lenovo worker is stable, then run auth-login locally.",
};
const ORIGIN = "https://jira3.tcsbank.ru";
export const MAX_SESSION_MS = 8 * 60 * 60 * 1000;
// The only diagnostic vocabulary a managed login failure may carry. Every
// value is a fixed code: no server text, URL, query, body, account, config,
// credential or cookie value is ever accepted or emitted.
export const AUTH_STAGES = Object.freeze([
  "provider-startup",
  "jira-redirect",
  "idhub-state",
  "idhub-password",
  "otp-request",
  "otp-action",
  "form-post",
  "handoff",
  "handoff-reentry",
  "handoff-follow",
  "reentry",
  "jira-callback",
  "jira-landing",
  "cookies",
  "wiki-read",
  ...[1, 2, 3].flatMap((i) => [`wiki-rest-${i}`, `wiki-html-${i}`]),
  "proof",
]);
export const AUTH_REASONS = Object.freeze([
  "startup",
  "integrity",
  "config",
  "request",
  "redirect",
  "http-status",
  "response",
  "step",
  "enrollment",
  "cooldown",
  "page",
  "otp",
  "form",
  "form-count",
  "form-action",
  "form-fields",
  "form-content",
  "handoff-missing",
  "handoff-boundary",
  "handoff-query",
  "handoff-context",
  "landing",
  "cookies",
  "verify",
  "timeout",
]);
// Exact keys and exact allowlisted values. Anything else (extra fields, foreign
// strings, loose types) is not a diagnostic and the generic failure is used.
export function authDiagnostic(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const keys = Object.keys(value).sort();
  if (keys.join() !== "reason,stage" && keys.join() !== "reason,stage,status")
    return null;
  if (
    !AUTH_STAGES.includes(value.stage) ||
    !AUTH_REASONS.includes(value.reason)
  )
    return null;
  if (
    value.status !== undefined &&
    (!Number.isInteger(value.status) ||
      value.status < 100 ||
      value.status > 599)
  )
    return null;
  return Object.freeze(
    value.status === undefined
      ? { stage: value.stage, reason: value.reason }
      : { stage: value.stage, reason: value.reason, status: value.status }
  );
}
const LEGACY_HINT =
  "On Lenovo, restore the explicitly provisioned legacy Jira session for unmigrated operations. Never relay credentials through Dell or the queue. Recover existing writes with the original --op-id.";
export class JiraSessionError extends Error {
  constructor(code, message, hint = LEGACY_HINT, status) {
    super(message);
    this.name = "JiraSessionError";
    this.code = code;
    this.hint = hint;
    if (status !== undefined) this.status = status;
  }
}
export class ManagedAuthError extends JiraSessionError {
  constructor(
    code = "JIRA_AUTH_REQUIRED",
    message = "Managed Jira login required",
    diagnostic
  ) {
    const detail = authDiagnostic(diagnostic);
    super(code, message, OPERATOR_GUIDANCE[code] ?? HINT, detail?.status);
    if (detail) {
      this.stage = detail.stage;
      this.reason = detail.reason;
      this.detail = detail;
    }
  }
}
const fail = (code, message, diagnostic) => {
  throw new ManagedAuthError(code, message, diagnostic);
};
// A confirmed local infrastructure, network or timeout failure must not
// permanently pause renewal. Credential, binding and close failures keep it.
export function isTransientLoginFailure(cause) {
  if (cause?.status === 401 || cause?.status === 403) return false;
  return (
    cause?.code === "JIRA_AUTH_LOCAL_UNAVAILABLE" ||
    cause?.stage === "provider-startup" ||
    cause?.reason === "request" ||
    cause?.reason === "timeout"
  );
}
// The CLI serializes only these fields, so no other part of a failure escapes.
export function authErrorFields(error) {
  return {
    ...(Number.isInteger(error?.status) ? { httpStatus: error.status } : {}),
    ...(error instanceof ManagedAuthError && error.stage
      ? { stage: error.stage, reason: error.reason }
      : {}),
  };
}
export function sessionValues(value) {
  if (
    !value ||
    typeof value.cookie !== "string" ||
    value.cookie.length > 65536 ||
    !/^[\x20-\x7e]+$/.test(value.cookie) ||
    !/^[^=;\s]+\s*=/.test(value.cookie) ||
    (value.atlToken !== undefined &&
      (typeof value.atlToken !== "string" ||
        !/^[\x21-\x7e]{1,2048}$/.test(value.atlToken)))
  )
    fail(
      "JIRA_AUTH_PROVIDER_RESULT",
      "Login provider returned an invalid session"
    );
  return {
    cookie: value.cookie,
    ...(value.atlToken === undefined ? {} : { atlToken: value.atlToken }),
  };
}
export function loginResponse(response, requestUrl, loginPages) {
  if (response.status === 401) return true;
  let candidate;
  try {
    const location = response.headers.get("location");
    if ([301, 302, 303, 307, 308].includes(response.status) && location)
      candidate = new URL(location, requestUrl);
    else if (response.url) candidate = new URL(response.url);
  } catch {
    return false;
  }
  return (
    !!candidate && loginPages.includes(candidate.origin + candidate.pathname)
  );
}
export function createSessionManager({
  vault,
  epoch,
  generation = epoch,
  runChecks = (fn) => fn(),
  binding,
  account,
  provider,
  verify,
  loginPages = [],
  now = Date.now,
  fetchImpl = globalThis.fetch,
}) {
  function record() {
    return runChecks(readRecord);
  }
  function readRecord() {
    const current = epoch();
    const saved = vault.load();
    if (
      !saved ||
      typeof saved.id !== "string" ||
      saved.binding !== binding ||
      saved.epoch !== current ||
      !Number.isSafeInteger(saved.expiresAt) ||
      saved.expiresAt <= now()
    )
      fail();
    return saved;
  }
  function options(value) {
    let rejected = false;
    return {
      origin: ORIGIN,
      ...sessionValues(value),
      fetchImpl: async (url, opts) => {
        if (rejected || (value.id && record().id !== value.id)) fail();
        let target;
        try {
          target = new URL(url);
        } catch {
          fail(
            "JIRA_AUTH_CONFIG",
            "Managed HTTP request must stay on Jira origin"
          );
        }
        if (target.origin !== ORIGIN || target.username || target.password)
          fail(
            "JIRA_AUTH_CONFIG",
            "Managed HTTP request must stay on Jira origin"
          );
        const response = await fetchImpl(target, {
          ...opts,
          redirect: "manual",
        });
        if (loginResponse(response, url, loginPages)) {
          rejected = true;
          if (value.id && vault.invalidate) {
            try {
              vault.invalidate(value.id);
            } catch {
              fail("JIRA_AUTH_LOCAL_UNAVAILABLE", "Session revocation failed");
            }
          }
          fail();
        }
        return response;
      },
    };
  }
  async function prove(value) {
    try {
      if ((await verify(options(value), account)) !== true) fail();
    } catch (error) {
      if (
        error instanceof ManagedAuthError &&
        error.code === "JIRA_AUTH_LOCAL_UNAVAILABLE"
      )
        fail(error.code, "Session storage unavailable during verification");
      const status = error?.status ?? error?.cause?.status;
      if (
        !(error instanceof ManagedAuthError) &&
        status !== 401 &&
        status !== 403
      ) {
        const transportError =
          error?.transportError ?? error?.cause?.transportError;
        if (transportError === "timeout" || transportError === "network")
          fail(
            "JIRA_AUTH_REQUIRED",
            "Jira account/session verification failed",
            {
              stage: "proof",
              reason: transportError === "timeout" ? "timeout" : "request",
            }
          );
      }
      fail("JIRA_AUTH_REQUIRED", "Jira account/session verification failed", {
        stage: "proof",
        reason: "verify",
      });
    }
  }
  return {
    options() {
      return options(record());
    },
    async login({
      reuse = false,
      confirmLegacyPause = false,
      activateProfile,
    } = {}) {
      const activating = activateProfile !== undefined;
      if (
        activating &&
        (reuse ||
          confirmLegacyPause ||
          activateProfile !== binding ||
          !/^[a-f0-9]{64}$/.test(binding) ||
          typeof vault.claimActivation !== "function")
      )
        fail("JIRA_AUTH_CONFIG", "Expected a matching managed TOTP profile");
      if (reuse && confirmLegacyPause)
        fail(
          "JIRA_AUTH_CONFIG",
          "Legacy pause recovery cannot reuse a stored session"
        );
      return vault.exclusive(async () => {
        if (reuse) {
          const reuseStarted = Date.now();
          try {
            const saved = record();
            recordTimingEvent({
              action_type: "jira:auth:reuse",
              stage: "auth",
              tool: "t-jira",
              host: process.env.T_OPERATION_HOST ?? "lenovo",
              duration_ms: Date.now() - reuseStarted,
              outcome: "ok",
              recovered: true,
            });
            return {
              ok: true,
              outcome: "authenticated",
              verified: true,
              expiresAt: saved.expiresAt,
            };
          } catch (error) {
            if (error.code !== "JIRA_AUTH_REQUIRED") throw error;
          }
        }
        const initial = generation();
        const sessionEpoch = generation === epoch ? initial : epoch();
        // One operator confirmation may resume a pause recorded before this
        // revision. The profile facts are verified and the single use is
        // recorded here, under the login lock and before any provider work.
        if (confirmLegacyPause) {
          if (typeof vault.claimLegacyPause !== "function")
            fail(
              "JIRA_AUTH_CONFIG",
              "Legacy pause recovery is unavailable for this profile"
            );
          vault.claimLegacyPause();
        }
        if (activating) vault.claimActivation();
        const started = vault.beginLogin?.(reuse);
        // A proven local infrastructure fault must not permanently pause an
        // already enabled renewal. Credential, binding and close paths never
        // call this, so they keep the durable pause.
        const restore = () => {
          if (started?.enabled !== true) return;
          try {
            if (typeof started.restore === "function") started.restore();
            else vault.finishLogin?.();
          } catch {
            // Fail closed: the original failure remains authoritative.
          }
        };
        let received;
        try {
          received = await provider({ confirmLegacyPause, activating });
        } catch (cause) {
          if (
            (confirmLegacyPause || activating) &&
            cause instanceof ManagedAuthError
          ) {
            if (cause.code === "JIRA_AUTH_CONFIG")
              fail(cause.code, "Invalid local recovery configuration");
            if (cause.code === "JIRA_AUTH_LOCAL_UNAVAILABLE")
              fail(cause.code, "Local recovery unavailable");
          }
          // A provider startup, network or timeout fault is transient local
          // infrastructure; a login-stage failure is a failed or uncertain
          // credential attempt.
          if (isTransientLoginFailure(cause)) await restore();
          fail(
            "JIRA_AUTH_LOGIN_FAILED",
            "Local login did not complete",
            cause?.detail
          );
        }
        const value = sessionValues(received);
        try {
          await prove(value);
        } catch (cause) {
          if (isTransientLoginFailure(cause)) await restore();
          throw cause;
        }
        let storing = false,
          expiresAt;
        try {
          if (
            received.expiresAt !== undefined &&
            !Number.isSafeInteger(received.expiresAt)
          )
            fail(
              "JIRA_AUTH_PROVIDER_RESULT",
              "Login provider returned an invalid expiry"
            );
          expiresAt = Math.min(
            now() + MAX_SESSION_MS,
            received.expiresAt ?? Infinity
          );
          if (!Number.isSafeInteger(expiresAt) || expiresAt <= now()) fail();
          const id = randomUUID();
          // Persist retry eligibility while still holding the login lock.
          // A failed session write may also take the state directory offline.
          if (started?.enabled) started.restore?.();
          storing = true;
          const checkWorker = () => {
            if (generation() !== initial)
              fail("JIRA_AUTH_WORKER_CHANGED", "Worker changed during login");
          };
          checkWorker();
          const publication = await vault.save(
            {
              ...value,
              id,
              epoch: sessionEpoch,
              binding,
              expiresAt,
            },
            checkWorker
          );
          if (publication?.publishedId !== id)
            try {
              if (record().id !== id)
                fail(
                  "JIRA_AUTH_LOCAL_UNAVAILABLE",
                  "Stored session could not be verified"
                );
              checkWorker();
            } catch (error) {
              vault.invalidate?.(id);
              throw error;
            }
        } catch (error) {
          if (
            storing ||
            error?.code === "JIRA_AUTH_WORKER_CHANGED" ||
            error?.code === "JIRA_AUTH_LOCAL_UNAVAILABLE"
          )
            restore();
          throw error;
        }
        try {
          vault.finishLogin?.();
        } catch (error) {
          // The verified session is already stored. Retry the local enable
          // write once (bounded) before restoring or failing closed.
          try {
            vault.finishLogin?.();
          } catch {
            restore();
            throw error;
          }
        }
        if (expiresAt <= now()) fail();
        recordTimingEvent({
          action_type: "jira:auth:login",
          stage: "auth",
          tool: "t-jira",
          host: process.env.T_OPERATION_HOST ?? "lenovo",
          duration_ms: 0,
          outcome: "ok",
        });
        return {
          ok: true,
          outcome: "authenticated",
          verified: true,
          expiresAt,
        };
      });
    },
    async check() {
      const saved = record();
      await prove(saved);
      if (record().id !== saved.id) fail();
      return {
        ok: true,
        outcome: "authenticated",
        verified: true,
        expiresAt: saved.expiresAt,
      };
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
  return opId
    ? [{ kind: "status", argv: ["status", "--op-id", opId] }, operator]
    : [operator];
}

export function loginActions(opId) {
  const login = {
    kind: "operator",
    argv: ["auth-login", "--mode", "lenovo-local"],
  };
  return opId
    ? [
        { kind: "status", argv: ["status", "--op-id", opId] },
        login,
        { kind: "resume", argv: ["resume", "--op-id", opId] },
      ]
    : [login];
}

export function managedWriteReceipt(result, transport, opId) {
  if (!transport.authRequired || result.state === "Completed") return result;
  return {
    ...result,
    error: {
      code: "JIRA_AUTH_REQUIRED",
      message: "Managed Jira login required; inspect original operation",
    },
    next_actions: loginActions(opId),
  };
}
