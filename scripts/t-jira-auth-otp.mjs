import { normalize } from "node:path";
// Approved local TOTP enrollment and non-secret attempt state. No CLI exposes codes.
import {
  readFileSync,
  writeFileSync,
  lstatSync,
  openSync,
  closeSync,
  fsyncSync,
  fstatSync,
  renameSync,
  unlinkSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { dirname, join } from "node:path";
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
// One typed refusal covers every ineligible confirmed recovery: no profile,
// no matching state, a changed binding, no code ever issued, an active pause
// created after this revision, or an already spent single use. The operator
// keeps the ordinary local auth-login path in every case.
const legacyIneligible = () =>
  new ManagedAuthError(
    "JIRA_AUTH_PAUSED",
    "Legacy pause recovery is not eligible for this profile"
  );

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

// The claim file is not a credential and holds no profile input. Its presence
// records that this revision has already started a login attempt or created a
// pause, so a pause of that generation never qualifies as a legacy pause.
const CLAIM_FILE = "legacy-pause.json";
const CLAIM_SCHEMA = "t-jira-auth-legacy-pause/1";

// All writes happen under the existing cross-process login lock. This file
// contains only a configuration digest, pause flag, last reserved time and an
// optional bounded count of unfinished automatic attempts.
export function otpState(path, binding, checkPrivate, now = Date.now) {
  const claimPath = join(dirname(path), CLAIM_FILE);
  // The stored object, unchanged. A pause written before this revision has no
  // claim record; one written here always does.
  function stored() {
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
      return value;
    } catch (error) {
      if (error.code === "ENOENT") return null;
      throw unavailable();
    }
  }
  function read() {
    const value = stored();
    if (!value)
      return { binding, paused: true, lastIssuedAt: -1, infraFailures: 0 };
    return {
      binding,
      paused: value.binding !== binding || value.paused,
      lastIssuedAt: value.lastIssuedAt,
      infraFailures: value.infraFailures ?? 0,
      retryAt: value.retryAt,
    };
  }
  // Presence is the whole claim; a corrupt record still means fail closed.
  function claimed() {
    try {
      const st = lstatSync(claimPath);
      if (!st.isFile() || st.isSymbolicLink() || st.size > 256)
        throw unavailable();
      checkPrivate(claimPath);
      const bytes = readFileSync(claimPath);
      if (bytes.length > 256) throw unavailable();
      const value = JSON.parse(bytes.toString("utf8"));
      if (
        !value ||
        typeof value !== "object" ||
        Array.isArray(value) ||
        Object.keys(value).sort().join() !== "claimedAt,schema" ||
        value.schema !== CLAIM_SCHEMA ||
        !Number.isSafeInteger(value.claimedAt) ||
        value.claimedAt < 0
      )
        throw unavailable();
      return true;
    } catch (error) {
      if (error.code === "ENOENT") return false;
      throw unavailable();
    }
  }
  // Durably record the single use (or the new pause) before any provider work.
  // An existing record stays authoritative, so the file is create-only; a
  // colliding or pre-existing record must still be a valid claim, otherwise
  // the state fails closed instead of re-authorizing an old pause.
  function claim(exclusive = false, target = claimPath) {
    const stamp = now();
    try {
      const fd = openSync(target, "wx", 0o600);
      try {
        writeFileSync(
          fd,
          JSON.stringify({
            schema: CLAIM_SCHEMA,
            claimedAt: Number.isSafeInteger(stamp) && stamp > 0 ? stamp : 0,
          })
        );
        fsyncSync(fd);
      } finally {
        closeSync(fd);
      }
    } catch (error) {
      if (error.code !== "EEXIST") throw unavailable();
      if (exclusive) throw legacyIneligible();
      if (!claimed()) throw unavailable();
      return;
    }
    checkPrivate(target);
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
    claimActivation() {
      // A current binding (even paused by close or failure) needs local recovery.
      // Keep the claim across profile rotations so an old signed request stays spent.
      if (stored()?.binding === binding) throw paused();
      claim(true, join(dirname(path), `activation-${binding}.json`));
    },
    requireActive() {
      const value = read();
      if (value.paused || value.retryAt > now() || value.lastIssuedAt <= 0)
        throw paused();
    },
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
      // Claim this generation before its pause exists. A state write that then
      // fails can never leave a pause that still qualifies as a legacy pause.
      claim();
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
      // An explicit close is a new pause and never legacy-recoverable: the
      // claim is durable before the pause it covers.
      claim();
      save({ ...read(), paused: true, infraFailures: 0 });
    },
    // Verify the pre-upgrade pause and spend its single use. Callers hold the
    // login lock; the record is written before the provider runs, so a replay,
    // a later close or a failed attempt can never reach the provider again.
    claimLegacyPause() {
      const value = stored();
      if (
        !value ||
        value.binding !== binding ||
        value.paused !== true ||
        !Number.isSafeInteger(value.lastIssuedAt) ||
        value.lastIssuedAt <= 0 ||
        claimed()
      )
        throw legacyIneligible();
      claim(true);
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

// A confirmed recovery must see the whole local truth: the readable session
// file and, when the installed runtime still uses it, the legacy memory broker.
// Neither loader may start a process; an absent store is simply no session.
export function firstActiveSession(...loaders) {
  for (const load of loaders) {
    let value = null;
    try {
      value = load();
    } catch (error) {
      if (
        !(error instanceof ManagedAuthError) ||
        error.code !== "JIRA_AUTH_REQUIRED"
      )
        throw error;
    }
    if (value) return value;
  }
  return null;
}

// After a code has been issued, a touched enrollment file may hold a different
// seed. Its metadata cannot prove which seed produced an earlier code, so any
// doubt is a typed configuration refusal until a fresh local activation.
export function directRecoveryFile(file, configured) {
  const stat = lstatSync(configured);
  if (
    !stat.isFile() ||
    stat.isSymbolicLink() ||
    stat.nlink !== 1 ||
    file.toLowerCase() !== normalize(configured).toLowerCase()
  )
    throw invalid();
}
export function recoverySnapshot(
  file,
  state,
  configPath,
  configured = file,
  originalConfig = configPath
) {
  directRecoveryFile(file, configured);
  if (configPath) directRecoveryFile(configPath, originalConfig);
  if (configPath) checkEnrollmentUnchanged(state, lstatSync(configPath));
  const fd = openSync(file, "r");
  try {
    const before = fstatSync(fd);
    if (!before.isFile() || before.nlink !== 1 || before.size > 4096)
      throw invalid();
    checkEnrollmentUnchanged(state, before);
    const data = readFileSync(fd);
    const after = fstatSync(fd);
    if (
      data.length !== before.size ||
      after.size !== before.size ||
      after.mtimeMs !== before.mtimeMs ||
      after.ctimeMs !== before.ctimeMs
    )
      throw invalid();
    return data;
  } finally {
    closeSync(fd);
  }
}
export function checkEnrollmentUnchanged(state, stat) {
  const issued = state.lastIssuedAt();
  if (
    issued > 0 &&
    [stat?.mtimeMs, stat?.ctimeMs, stat?.birthtimeMs].some(
      (time) => !Number.isFinite(time) || time <= 0 || time > issued
    )
  )
    throw invalid();
}

// A confirmed recovery needs no active session and spends its durable single
// use in the state store before the provider runs. The loader keeps its own
// typed refusal; only the ordinary missing-session refusal is absorbed.
export function claimLegacyPause(load, claim) {
  let active = null;
  try {
    active = load();
  } catch (error) {
    if (
      !(error instanceof ManagedAuthError) ||
      error.code !== "JIRA_AUTH_REQUIRED"
    )
      throw error;
  }
  if (active)
    throw new ManagedAuthError(
      "JIRA_AUTH_PAUSED",
      "An active managed session already exists; legacy pause recovery is unnecessary"
    );
  claim();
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

// A confirmed recovery must see both visible stores: the readable session file
// and, when the installed runtime still uses it, the legacy memory broker. The
// broker is only read; loading never starts it and never writes a session.
export function legacySessionCheck(store, old) {
  return () =>
    firstActiveSession(store.loadForRecovery ?? store.load, old.load);
}
export async function clearBoth(clearFile, legacy) {
  try {
    await clearFile();
  } finally {
    await legacy.clear();
  }
}

export function wireRecovery(store, old, state) {
  const clearFile = store.clear;
  store.clear = () => clearBoth(clearFile, old);
  if (!state) return;
  store.beginLogin = (reuse) => state.begin(reuse);
  store.finishLogin = () => state.enable();
  store.claimActivation = () => state.claimActivation();
  store.claimLegacyPause = () =>
    claimLegacyPause(legacySessionCheck(store, old), () => {
      state.claimLegacyPause();
    });
}
