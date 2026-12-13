// Approved local TOTP enrollment and non-secret attempt state. No CLI exposes codes.
import {
  readFileSync,
  writeFileSync,
  lstatSync,
  renameSync,
  unlinkSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";
import { TOTP, URI } from "./t-jira-otpauth-vendor.mjs";
import { ManagedAuthError } from "./t-jira-auth-core.mjs";

const invalid = () =>
  new ManagedAuthError(
    "JIRA_AUTH_CONFIG",
    "Configure the approved local TOTP binding"
  );
const unavailable = () =>
  new ManagedAuthError(
    "JIRA_AUTH_LOCAL_UNAVAILABLE",
    "Local TOTP state unavailable"
  );
const paused = () =>
  new ManagedAuthError(
    "JIRA_AUTH_PAUSED",
    "Automatic login paused; run auth-login locally"
  );
const otpFailed = () =>
  new ManagedAuthError("JIRA_AUTH_LOGIN_FAILED", "Local TOTP unavailable", {
    stage: "otp-request",
    reason: "otp",
  });

export function otpProfile(value) {
  if (
    !value ||
    Object.keys(value).sort().join() !== "file,issuer,label" ||
    ![value.file, value.issuer, value.label].every(
      (v) =>
        typeof v === "string" &&
        v.length > 0 &&
        v.length <= 2048 &&
        !/[\r\n\0]/.test(v)
    )
  )
    throw invalid();
  return value;
}

export function parseBinding(uri, { issuer, label }) {
  try {
    if (
      typeof uri !== "string" ||
      uri.length > 4096 ||
      !uri.startsWith("otpauth://totp/") ||
      /[\s#]/.test(uri)
    )
      throw invalid();
    const url = new URL(uri),
      names = new Set();
    if (url.host !== "totp" || url.username || url.password) throw invalid();
    for (const [name] of url.searchParams) {
      if (
        !["secret", "issuer", "algorithm", "digits", "period"].includes(name) ||
        names.has(name)
      )
        throw invalid();
      names.add(name);
    }
    const seed = url.searchParams.get("secret") ?? "";
    if (!/^[A-Z2-7]+$/.test(seed)) throw invalid();
    const otp = URI.parse(uri);
    if (
      !(otp instanceof TOTP) ||
      otp.issuer !== issuer ||
      otp.label !== label ||
      ![label, issuer + ":" + label, issuer + ": " + label].includes(
        decodeURIComponent(url.pathname.slice(1))
      ) ||
      otp.digits !== 6 ||
      !["SHA1", "SHA256", "SHA512"].includes(otp.algorithm) ||
      otp.secret.base32 !== seed ||
      otp.secret.bytes.length < 16 ||
      !Number.isSafeInteger(otp.period) ||
      otp.period < 15 ||
      otp.period > 60
    )
      throw invalid();
    return otp;
  } catch {
    throw invalid();
  }
}

// The lock is also the durable fail-closed guard if pause persistence fails.
// Never release it automatically in that case, even after clearing the broker.
export function createLoginGuard(path, state) {
  let retain = false;
  return {
    async exclusive(fn) {
      try {
        writeFileSync(path, "", { flag: "wx", mode: 0o600 });
      } catch (error) {
        if (error.code !== "EEXIST")
          throw new ManagedAuthError(
            "JIRA_AUTH_LOCAL_UNAVAILABLE",
            "Local authentication lock unavailable"
          );
        throw new ManagedAuthError(
          "JIRA_AUTH_BUSY",
          "Local authentication operation is locked; inspect before retrying"
        );
      }
      retain = false;
      try {
        return await fn();
      } finally {
        if (!retain) unlinkSync(path);
      }
    },
    async clear(clearSession) {
      try {
        state?.pause();
      } catch (error) {
        retain = true;
        throw error;
      } finally {
        await clearSession();
      }
    },
  };
}

// Automatic renewal is retried only while a verified login can still succeed.
// The bound stops a persistent local infrastructure fault from looping.
export const MAX_INFRA_RETRIES = 3;

// All writes happen under the existing cross-process login lock. This file
// contains only a configuration digest, pause flag, last reserved time and an
// optional bounded count of unfinished automatic attempts.
export function otpState(path, binding, checkPrivate, now = Date.now) {
  function read() {
    try {
      const st = lstatSync(path);
      if (!st.isFile() || st.isSymbolicLink() || st.size > 2048)
        throw unavailable();
      checkPrivate(path);
      const bytes = readFileSync(path);
      if (bytes.length > 2048) throw unavailable();
      const value = JSON.parse(bytes.toString("utf8"));
      const keys = value ? Object.keys(value).sort().join() : "";
      if (
        !value ||
        (keys !== "binding,lastIssuedAt,paused" &&
          keys !== "binding,infraFailures,lastIssuedAt,paused" &&
          keys !== "binding,infraFailures,lastIssuedAt,paused,retryAt") ||
        (value.retryAt !== undefined &&
          (!Number.isSafeInteger(value.retryAt) ||
            value.retryAt < 0 ||
            value.infraFailures !== MAX_INFRA_RETRIES)) ||
        !/^[0-9a-f]{64}$/.test(value.binding) ||
        typeof value.paused !== "boolean" ||
        !Number.isSafeInteger(value.lastIssuedAt) ||
        value.lastIssuedAt < -1 ||
        (value.infraFailures !== undefined &&
          (!Number.isSafeInteger(value.infraFailures) ||
            value.infraFailures < 0 ||
            value.infraFailures > MAX_INFRA_RETRIES))
      )
        throw unavailable();
      return {
        binding,
        paused: value.binding !== binding || value.paused,
        lastIssuedAt: value.lastIssuedAt,
        infraFailures: value.infraFailures ?? 0,
        retryAt: value.retryAt,
      };
    } catch (error) {
      if (error.code === "ENOENT")
        return { binding, paused: true, lastIssuedAt: -1, infraFailures: 0 };
      throw unavailable();
    }
  }
  function save(value) {
    const tmp = `${path}.${randomUUID()}.tmp`;
    try {
      writeFileSync(
        tmp,
        JSON.stringify({
          binding: value.binding,
          lastIssuedAt: value.lastIssuedAt,
          paused: value.paused,
          retryAt: value.infraFailures ? value.retryAt : undefined,
          ...(value.infraFailures > 0
            ? { infraFailures: value.infraFailures }
            : {}),
        }),
        { flag: "wx", mode: 0o600 }
      );
      checkPrivate(tmp);
      renameSync(tmp, path);
    } catch {
      throw unavailable();
    } finally {
      try {
        unlinkSync(tmp);
      } catch {}
    }
  }
  return {
    begin(automatic) {
      const value = read();
      if (automatic && value.paused) throw paused();
      if (automatic && value.retryAt > now())
        throw new ManagedAuthError(
          "JIRA_AUTH_LOCAL_UNAVAILABLE",
          "Automatic login deferred after local failures; retry later"
        );
      const infraFailures = automatic
        ? Math.min(value.infraFailures + 1, MAX_INFRA_RETRIES)
        : 0;
      save({ ...value, paused: true, infraFailures, retryAt: undefined });
      const enabled = !value.paused;
      return {
        enabled,
        // After the initial burst, allow one on-demand probe per cooldown.
        restore() {
          if (!enabled) return false;
          const current = read();
          const exhausted = current.infraFailures >= MAX_INFRA_RETRIES;
          save({
            ...current,
            paused: false,
            retryAt: exhausted ? now() + 5 * 60_000 : undefined,
          });
          return true;
        },
      };
    },
    enable() {
      save({ ...read(), paused: false, infraFailures: 0 });
    },
    pause() {
      save({ ...read(), paused: true, infraFailures: 0 });
    },
    lastIssuedAt() {
      return read().lastIssuedAt;
    },
    reserve(time) {
      const value = read();
      if (!Number.isSafeInteger(time) || time <= value.lastIssuedAt)
        throw otpFailed();
      save({ ...value, lastIssuedAt: time });
    },
  };
}

// One callback per login. Reserve the interval before returning any code.
// A second challenge waits for a new interval; never submit an expired code.
export function otpSource({
  otp,
  state,
  now = Date.now,
  sleep = (ms, signal) => delay(ms, undefined, { signal }),
}) {
  let calls = 0,
    active = false;
  return async (signal) => {
    if (active || ++calls > 2) throw otpFailed();
    active = true;
    try {
      const period = otp.period * 1000;
      for (let attempt = 0; attempt < 3; attempt++) {
        signal?.throwIfAborted();
        const last = state.lastIssuedAt(),
          time = now();
        if (!Number.isSafeInteger(time) || time < 0 || last > time)
          throw otpFailed();
        const start = otp.counter({ timestamp: time }) * period;
        const remaining = otp.remaining({ timestamp: time });
        if (start > last && remaining >= 5000) {
          state.reserve(start);
          signal?.throwIfAborted();
          const after = now();
          if (
            otp.counter({ timestamp: after }) * period === start &&
            after >= time &&
            otp.remaining({ timestamp: after }) >= 5000
          ) {
            const code = otp.generate({ timestamp: after });
            if (!/^\d{6}$/.test(code)) throw otpFailed();
            return code;
          }
        } else {
          await sleep(remaining, signal);
        }
      }
      throw otpFailed();
    } catch {
      throw otpFailed();
    } finally {
      active = false;
    }
  };
}
