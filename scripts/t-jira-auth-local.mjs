// Local Windows integration. Only an explicitly trusted, pinned provider may log in.
import { createHash } from "node:crypto";
import { fork, spawn } from "node:child_process";
import { realpathSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
export { clearBoth, legacySessionCheck } from "./t-jira-auth-otp.mjs";
import { runProvider } from "./t-jira-auth-provider.mjs";
import {
  parseIdHubSettings,
  parseWikiSettings,
  validateWikiIds,
} from "./t-jira-auth-idhub.mjs";
import {
  wireRecovery,
  recoverySnapshot,
  createLoginGuard,
  otpProfile,
  otpState,
  parseBinding,
  otpSource,
} from "./t-jira-auth-otp.mjs";
import { ManagedAuthError, createSessionManager } from "./t-jira-auth-core.mjs";
import { JiraTransport } from "./jira_protocol/protocol.mjs";
import {
  AUTH_STATES,
  callSync,
  helperEnv,
  startBroker,
  validAuthState,
} from "./t-jira-auth-broker.mjs";
export { AUTH_STATES };
export {
  classifyLocalAuthError,
  inspectSessionFile,
  localBrokerState,
  localReadiness,
} from "./t-jira-auth-readiness.mjs";
import {
  classifyLocalAuthError,
  localReadiness,
} from "./t-jira-auth-readiness.mjs";
export {
  checkProfileInput,
  decodeEnrollment,
} from "./t-jira-auth-profile-input.mjs";
import {
  checkProfileInput,
  decodeEnrollment,
} from "./t-jira-auth-profile-input.mjs";
import {
  bounded,
  configFail,
  fail,
  hasBlockedRuntime,
  inside,
  localPath,
} from "./t-jira-auth-local-util.mjs";
export { hasBlockedRuntime };

import { fileVault } from "./t-jira-auth-file.mjs";
import {
  documentsDirectory,
  nativeCheck,
  withNativeChecks,
  sessionRootFrom,
} from "./t-jira-auth-storage.mjs";

const digest = (data) => createHash("sha256").update(data).digest("hex");
function native(input) {
  return nativeCheck(input, true);
}
function privatePath(path) {
  if (native({ action: "private", path }) !== "private") configFail();
}
function privateFile(root, path) {
  const real = localPath(path);
  if (dirname(real).toLowerCase() !== root.toLowerCase()) configFail();
  privatePath(real);
  return real;
}
const BASE_KEYS = [
  "account",
  "brokerKeyFile",
  "brokerPort",
  "loginPages",
  "passwordFile",
  "providerFile",
  "providerSha256",
  "schema",
  "workerPidFile",
];
function readConfig(env) {
  if (
    process.platform !== "win32" ||
    env.JIRA_PROTOCOL_TEST_MODE === "1" ||
    env.NODE_TLS_REJECT_UNAUTHORIZED === "0"
  )
    configFail();
  const local = localPath(env.LOCALAPPDATA);
  const root = localPath(join(local, "task-runner", "jira-auth"));
  const repo = realpathSync(fileURLToPath(new URL("../", import.meta.url)));
  if (!inside(local, root) || inside(repo, root) || inside(root, repo))
    configFail();
  privatePath(root);
  const sessionDirectory = () => {
    const documents = documentsDirectory();
    const storeRoot = sessionRootFrom(documents);
    if (
      !inside(documents, storeRoot) ||
      inside(repo, documents) ||
      inside(repo, storeRoot) ||
      inside(storeRoot, repo) ||
      storeRoot.toLowerCase() === root.toLowerCase()
    )
      configFail();
    return storeRoot;
  };
  const path = privateFile(root, env.T_JIRA_AUTH_CONFIG);
  const raw = bounded(path, 16384),
    c = JSON.parse(raw.toString("utf8"));
  const keys = Object.keys(c ?? {}).sort();
  if (
    !c ||
    typeof c !== "object" ||
    c.schema !== "t-jira-auth-config/1" ||
    !BASE_KEYS.every((key) => keys.includes(key)) ||
    !keys.every(
      (key) => BASE_KEYS.includes(key) || key === "idHub" || key === "otp"
    ) ||
    typeof c.account !== "string" ||
    !/^[a-z0-9._@-]+$/i.test(c.account) ||
    !/^[0-9a-f]{64}$/.test(c.providerSha256 ?? "") ||
    !Number.isInteger(c.brokerPort) ||
    c.brokerPort < 1024 ||
    c.brokerPort > 65535 ||
    !Array.isArray(c.loginPages) ||
    !c.loginPages.length ||
    c.loginPages.length > 16
  )
    configFail();
  for (const page of c.loginPages) {
    if (typeof page !== "string") configFail();
    const url = new URL(page);
    if (
      url.protocol !== "https:" ||
      url.username ||
      url.password ||
      page !== url.origin + url.pathname
    )
      configFail();
  }
  // Optional explicit ID Hub descriptors. They are validated here and again by
  // the pinned provider; missing values are never guessed or defaulted.
  let idHub;
  if (keys.includes("idHub")) {
    try {
      idHub = parseIdHubSettings(c.idHub);
    } catch {
      configFail();
    }
  }
  const otp = keys.includes("otp") ? otpProfile(c.otp) : undefined;
  if (otp && !idHub) configFail();
  for (const input of [
    path,
    c.passwordFile,
    c.providerFile,
    c.brokerKeyFile,
    ...(otp ? [otp.file] : []),
  ])
    checkProfileInput(input);
  const keyPath = privateFile(root, c.brokerKeyFile);
  const key = bounded(keyPath, 32);
  if (key.length !== 32) configFail();
  return {
    root,
    sessionDirectory,
    c,
    idHub,
    otp,
    binding: digest(raw),
    configPath: path,
    keyPath,
    key,
  };
}
export function checkSessionIsolation(store, other) {
  if (store && (inside(other, store) || inside(store, other))) configFail();
}
function workerPaths(profile) {
  const { root } = profile;
  const workerPidFile = localPath(profile.c.workerPidFile);
  if (!/[\\/]worker\.pid$/i.test(workerPidFile)) configFail();
  privatePath(workerPidFile);
  if (
    digest(bounded(profile.configPath, 16384)) !== profile.binding ||
    !bounded(profile.keyPath, 32).equals(profile.key)
  )
    configFail();
  const raw = bounded(workerPidFile, 65536),
    p = JSON.parse(raw.toString("utf8"));
  if (
    !Number.isSafeInteger(p.pid) ||
    p.pid <= 0 ||
    p.marker !== "worker.py" ||
    !Array.isArray(p.command) ||
    typeof p.command[1] !== "string" ||
    !/^[A-Za-z]:[\\/].*[\\/]worker\.py$/i.test(p.command[1]) ||
    !p.binding?.queue
  )
    configFail();
  const shared = p.command[p.command.indexOf("--shared") + 1];
  if (!p.command.includes("--shared") || !shared) configFail();
  for (const other of [p.binding.queue, shared, p.binding.cwd].filter(
    Boolean
  )) {
    const resolved = realpathSync(other);
    checkSessionIsolation(profile.storeRoot, resolved);
    if (
      inside(resolved, root) ||
      inside(root, resolved) ||
      inside(resolved, workerPidFile)
    )
      configFail();
  }
  return { p, raw, workerPidFile };
}
function workerEpoch(profile) {
  const { root } = profile;
  const { p, raw, workerPidFile } = workerPaths(profile);
  const started = native({
    action: "worker",
    pid: p.pid,
    worker: p.command[1],
    privatePaths: [root, profile.configPath, profile.keyPath, workerPidFile],
  });
  if (!/^\d{10,20}$/.test(started)) configFail();
  if (digest(bounded(workerPidFile, 65536)) !== digest(raw)) configFail();
  return digest(JSON.stringify([p.pid, started, digest(raw)]));
}
// Keep synchronous preflight I/O separate from a potentially submitted login.
export function localPreflight(check) {
  try {
    return check();
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    fail("JIRA_AUTH_LOCAL_UNAVAILABLE", "Local validation unavailable");
  }
}
const fileEpoch = (binding) => digest(`t-jira-auth-file-epoch/1\0${binding}`);
export function durableEpoch(profile, validate = workerEpoch) {
  localPreflight(() => validate(profile));
  if (!/^[0-9a-f]{64}$/.test(profile?.binding ?? "")) configFail();
  return fileEpoch(profile.binding);
}
function launchBroker(profile, record) {
  return new Promise((resolve, reject) => {
    let child,
      timer,
      done = false,
      ready = false;
    function finish(ok) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      try {
        if (child?.connected) child.disconnect();
      } catch {}
      if (ok) {
        child.unref();
        resolve();
      } else {
        try {
          child?.kill();
        } catch {}
        reject(
          new ManagedAuthError(
            "JIRA_AUTH_LOCAL_UNAVAILABLE",
            "Memory broker could not be started"
          )
        );
      }
    }
    try {
      child = fork(fileURLToPath(import.meta.url), ["--broker-child"], {
        detached: true,
        stdio: ["ignore", "ignore", "ignore", "ipc"],
        execArgv: [],
        windowsHide: true,
        env: { ...helperEnv(), T_JIRA_AUTH_CONFIG: profile.configPath },
      });
      child.once("error", () => finish(false));
      child.once("exit", () => finish(false));
      child.on("message", (msg) => {
        if (msg?.type === "ready" && !ready) {
          ready = true;
          child.send({ type: "commit" }, (err) => {
            if (err) finish(false);
          });
        } else if (msg?.type === "committed" && ready) finish(true);
        else finish(false);
      });
      timer = setTimeout(() => finish(false), 35000);
      child.send({ type: "start", record }, (err) => {
        if (err) finish(false);
      });
    } catch {
      finish(false);
    }
  });
}
export function vault(profile, state) {
  const { root, key, c } = profile;
  const guard = createLoginGuard(join(root, "login.lock"), state);
  const call = (request) => callSync(key, c.brokerPort, request);
  const ignoreMissing = (error) => {
    if (error?.code !== "JIRA_AUTH_REQUIRED") throw error;
  };
  return {
    load() {
      try {
        return call({ action: "load" }).record;
      } catch (e) {
        ignoreMissing(e);
        return null;
      }
    },
    async save(record) {
      // Route replacement through the sanitized local client: the caller may
      // have inherited diagnostic TLS key logging, so it must never hold the
      // TLS session or its key material.
      try {
        call({ action: "replace", record });
        return;
      } catch (e) {
        ignoreMissing(e);
      }
      await launchBroker(profile, record);
    },
    clear() {
      return guard.clear(() => {
        try {
          call({ action: "clear" });
        } catch (e) {
          ignoreMissing(e);
        }
      });
    },
    invalidate(id) {
      try {
        call({ action: "invalidate", id });
      } catch (e) {
        ignoreMissing(e);
      }
    },
    exclusive: guard.exclusive,
  };
}
async function brokerChild() {
  if (hasBlockedRuntime()) process.exit(1);
  let broker,
    committed = false;
  process.once("disconnect", () => {
    if (!committed) {
      broker?.close();
      process.exit(1);
    }
  });
  process.once("message", async (msg) => {
    try {
      if (msg?.type !== "start") throw Error();
      const profile = readConfig(process.env);
      broker = await startBroker({
        key: profile.key,
        port: profile.c.brokerPort,
        record: msg.record,
        binding: profile.binding,
        epoch: () => workerEpoch(profile),
      });
      process.once("message", (ack) => {
        if (ack?.type !== "commit") {
          broker.close();
          process.exit(1);
        }
        committed = true;
        process.send({ type: "committed" });
      });
      process.send({ type: "ready" });
    } catch {
      broker?.close();
      process.exit(1);
    }
  });
}
// Standby broker is started by the operator once per worker epoch, outside any
// worker job, so worker-bound sessions can use replace without forking a child.
async function brokerStandbyChild() {
  if (hasBlockedRuntime()) process.exit(1);
  try {
    const profile = readConfig(process.env);
    await startBroker({
      key: profile.key,
      port: profile.c.brokerPort,
      record: null,
      standby: true,
      binding: profile.binding,
      epoch: () => workerEpoch(profile),
    });
  } catch {
    process.exit(1);
  }
}
// The operator entrypoint never reads the profile or starts TLS itself: it only
// re-execs a sanitized child, so inherited diagnostic settings such as
// NODE_OPTIONS=--tls-keylog=... or SSLKEYLOGFILE=... cannot log key material.
function brokerStandby() {
  return new Promise((resolve) => {
    let child,
      done = false;
    const finish = (code) => {
      if (done) return;
      done = true;
      try {
        child?.kill();
      } catch {}
      resolve(code);
    };
    process.once("SIGINT", () => finish(0));
    process.once("SIGTERM", () => finish(0));
    try {
      child = spawn(
        process.execPath,
        [fileURLToPath(import.meta.url), "--broker-standby-child"],
        {
          stdio: ["ignore", "ignore", "ignore"],
          windowsHide: true,
          env: helperEnv(process.env),
        }
      );
    } catch {
      return finish(1);
    }
    child.once("error", () => finish(1));
    child.once("exit", (code) => finish(Number.isInteger(code) ? code : 1));
  });
}
const selfEntry = (name) =>
  process.argv[1] &&
  process.argv[2] === name &&
  realpathSync(process.argv[1]) ===
    realpathSync(fileURLToPath(import.meta.url));
if (selfEntry("--broker-child") && process.send) await brokerChild();
if (selfEntry("--broker-standby")) process.exit(await brokerStandby());
if (selfEntry("--broker-standby-child")) await brokerStandbyChild();
// No echo, no command-line or environment transfer of OTP values.
export function requestOtp(
  signal,
  input = process.stdin,
  output = process.stderr
) {
  if (!input.isTTY || !output.isTTY || typeof input.setRawMode !== "function")
    configFail();
  return new Promise((resolve, reject) => {
    let value = "";
    const prior = input.isRaw;
    let done = false;
    const finish = (error) => {
      if (done) return;
      done = true;
      signal?.removeEventListener("abort", onEnd);
      input.off("data", onData);
      input.off("end", onEnd);
      input.off("error", onEnd);
      try {
        input.setRawMode(!!prior);
      } catch {
        error = true;
      }
      input.pause();
      output.write("\n");
      if (error)
        reject(
          new ManagedAuthError("JIRA_AUTH_LOGIN_FAILED", "OTP entry cancelled")
        );
      else resolve(value);
    };
    const onEnd = () => finish(true);
    const onData = (chunk) => {
      for (const char of String(chunk)) {
        if (char === "\r" || char === "\n") {
          finish(!/^\d{6,10}$/.test(value));
          return;
        }
        if (char === "\u0003" || char === "\u001b") {
          finish(true);
          return;
        }
        if (char === "\b" || char === "\u007f") value = value.slice(0, -1);
        else if (/\d/.test(char) && value.length < 10) value += char;
        else {
          finish(true);
          return;
        }
      }
    };
    if (signal?.aborted) {
      finish(true);
      return;
    }
    output.write("ID Hub one-time code (not echoed): ");
    input.setRawMode(true);
    signal?.addEventListener("abort", onEnd, { once: true });
    input.on("data", onData);
    input.once("end", onEnd);
    input.once("error", onEnd);
    input.resume();
  });
}
export function managedManager(env = process.env) {
  return withNativeChecks(() => createManagedManager(env));
}
function createManagedManager(env, wikiIds) {
  try {
    const profile = readConfig(env),
      { root, c, binding } = profile;
    const state = profile.otp
      ? otpState(join(root, "otp-state.json"), binding, (path) =>
          privateFile(root, path)
        )
      : null;
    const locate = profile.sessionDirectory;
    profile.sessionDirectory = () => {
      profile.storeRoot = locate();
      try {
        workerPaths(profile);
      } catch (error) {
        if (!(error instanceof ManagedAuthError))
          profile.cleanupRoot = profile.storeRoot;
        throw error;
      }
      return profile.storeRoot;
    };
    const store = fileVault(profile, state);
    wireRecovery(store, vault(profile, null), state);
    const provider = async ({ confirmLegacyPause }, wiki) => {
      if (!state && (!process.stdin.isTTY || !process.stderr.isTTY))
        configFail();
      const { adapter, password, callback } = localPreflight(() => {
        const adapter = privateFile(root, c.providerFile),
          password = privateFile(root, c.passwordFile);
        if (
          !adapter.toLowerCase().endsWith(".mjs") ||
          digest(bounded(adapter, 1024 * 1024)) !== c.providerSha256
        )
          configFail();
        let callback;
        if (state) {
          const file = privateFile(root, profile.otp.file);
          const otp = parseBinding(
            decodeEnrollment(
              confirmLegacyPause
                ? recoverySnapshot(
                    file,
                    state,
                    profile.configPath,
                    profile.otp.file,
                    env.T_JIRA_AUTH_CONFIG
                  )
                : bounded(file, 4096)
            ),
            profile.otp
          );
          callback = otpSource({ otp, state });
        } else {
          callback = requestOtp;
        }
        return { adapter, password, callback };
      });
      return runProvider(
        {
          account: c.account,
          adapter,
          password,
          sha: c.providerSha256,
          settings: wiki ?? profile.idHub,
          ...(wiki ? { wikiIds } : {}),
        },
        callback
      );
    };
    if (wikiIds) {
      return store.exclusive(async () => {
        const grantPath = join(root, "wiki-read.json");
        checkProfileInput(grantPath);
        const grant = JSON.parse(
          bounded(privateFile(root, grantPath), 2048).toString("utf8")
        );
        const settings = authorizedWikiSettings(
          grant,
          binding,
          profile.idHub,
          wikiIds
        );
        if (
          digest(bounded(privateFile(root, profile.configPath), 16384)) !==
          binding
        )
          configFail();
        store.preflight();
        localPreflight(() => workerEpoch(profile));
        durableEpoch(profile);
        state?.requireActive();
        return provider({ confirmLegacyPause: false }, settings);
      });
    }
    const manager = createSessionManager({
      vault: store,
      runChecks: withNativeChecks,
      epoch: () => durableEpoch(profile),
      generation: () => localPreflight(() => workerEpoch(profile)),
      binding,
      account: c.account,
      loginPages: c.loginPages,
      provider,
      verify: async (options, account) => {
        const { payload } = await new JiraTransport(options).request({
          path: "/rest/api/2/myself",
        });
        return (
          payload?.active === true &&
          typeof payload.name === "string" &&
          payload.name.toLowerCase() === account.toLowerCase()
        );
      },
    });
    const safe = (error) => {
      if (error instanceof ManagedAuthError) {
        if (!validAuthState(error.state)) {
          const state = classifyLocalAuthError(error, { profile });
          if (state) error.state = state;
        }
        throw error;
      }
      fail("JIRA_AUTH_LOCAL_UNAVAILABLE", "Local managed session unavailable");
    };
    return {
      automatic: !!state,
      options() {
        try {
          return manager.options();
        } catch (e) {
          return safe(e);
        }
      },
      async login(options) {
        try {
          store.preflight();
          return await manager.login(options);
        } catch (e) {
          return safe(e);
        }
      },
      async check() {
        try {
          const receipt = await manager.check();
          return localReadiness(receipt, profile);
        } catch (e) {
          return safe(e);
        }
      },
      async close() {
        try {
          return await manager.close();
        } catch (e) {
          return safe(e);
        }
      },
    };
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    configFail();
  }
}
export function managedOptions(env) {
  try {
    return managedManager(env).options();
  } catch (error) {
    if (error instanceof ManagedAuthError) throw error;
    fail("JIRA_AUTH_REQUIRED", "Local managed session unavailable");
  }
}

// Bind a private service grant to the exact managed profile without changing
// its raw digest, OTP state, recovery claim or Jira session.
export function authorizedWikiSettings(grant, binding, idHub, ids) {
  validateWikiIds(ids);
  if (
    !idHub ||
    !grant ||
    Object.keys(grant).sort().join() !== "pages,profileSha256,service" ||
    grant.service !== "https://wiki.tcsbank.ru" ||
    grant.profileSha256 !== binding ||
    ids.length !== 3 ||
    !Array.isArray(grant.pages) ||
    grant.pages.length !== 3 ||
    !ids.every((id, i) => grant.pages[i] === id)
  )
    configFail();
  const origin = grant.service;
  return parseWikiSettings({
    ...idHub,
    startUrl: origin + "/pages/viewpage.action?pageId=" + grant.pages[0],
    callbacks: [origin + "/plugins/servlet/samlsso/oidc"],
    landingPaths: [origin + "/pages/viewpage.action"],
    cookieNames: ["JSESSIONID"],
  });
}

export async function managedWikiPages(ids) {
  try {
    if (hasBlockedRuntime() || !Array.isArray(ids)) configFail();
    const batch = Object.freeze(Array.from(ids));
    validateWikiIds(batch);
    return await withNativeChecks(() =>
      createManagedManager(process.env, batch)
    );
  } catch {
    fail("WIKI_READ_FAILED", "Managed Wiki read failed");
  }
}
