// A trusted local provider runs in a separate process. Its stdout/stderr are
// discarded; the only supported protocol is local IPC with an explicit OTP
// prompt and a bounded, allowlisted failure stage.
import { fork } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync, statSync, realpathSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  AUTH_STAGES,
  ManagedAuthError,
  authDiagnostic,
  sessionValues,
} from "./t-jira-auth-core.mjs";
import { helperEnv } from "./t-jira-auth-broker.mjs";
const error = (detail) =>
  new ManagedAuthError(
    "JIRA_AUTH_LOGIN_FAILED",
    "Local login did not complete",
    detail
  );
const startup = (reason = "startup") =>
  Object.assign(error(), { detail: { stage: "provider-startup", reason } });
// The only failure message accepted from a child: exactly one enumerated stage,
// one enumerated reason, an optional observed status and nothing else. A child
// that sends anything more (or less) leaves only the generic failure.
export function failureDetail(message) {
  if (!message || typeof message !== "object" || Array.isArray(message))
    return null;
  if (
    Object.keys(message).sort().join() !== "diagnostic,type" ||
    message.type !== "failure"
  )
    return null;
  return authDiagnostic(message.diagnostic);
}

// Profile activation must exercise the local TOTP source before account proof.
export async function runManagedProvider(
  config,
  callback,
  activating,
  run = runProvider
) {
  if (!activating) return run(config, callback);
  let issued = false;
  const result = await run(config, async (signal) => {
    const code = await callback(signal);
    issued = true;
    return code;
  });
  if (!issued)
    throw new ManagedAuthError(
      "JIRA_AUTH_CONFIG",
      "Activation requires local TOTP issuance"
    );
  return result;
}

export function runProvider(config, requestOtp, { timeoutMs = 300000 } = {}) {
  return new Promise((resolve, reject) => {
    const abort = new AbortController();
    let child,
      timer,
      done = false,
      prompting = false,
      received = false,
      submitted = false,
      stage = "provider-startup",
      candidate,
      failure;
    function finish(ok, value, detail) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      abort.abort();
      try {
        if (child?.connected) child.disconnect();
      } catch {}
      try {
        if (child && child.exitCode === null && child.signalCode === null)
          child.kill();
      } catch {}
      if (ok) resolve(value);
      else reject(error(detail));
    }
    function launchFailure() {
      // Once a process exists, credential submission may already have begun.
      finish(false, undefined, child?.pid ? undefined : startup().detail);
    }
    function send(value) {
      if (!done)
        child.send(value, (e) => {
          if (e) launchFailure();
        });
    }
    try {
      child = fork(fileURLToPath(import.meta.url), ["--provider-child"], {
        stdio: ["ignore", "ignore", "ignore", "ipc"],
        execArgv: [],
        windowsHide: true,
        env: helperEnv(),
      });
      child.once("error", launchFailure);
      child.once("exit", (code, signal) => {
        if (received && code === 0 && !signal) return finish(true, candidate);
        // A reported failure counts only when that child then exits abnormally:
        // a clean exit, a signal or a missing failure stays generic.
        const detail =
          failure && !received && !signal && code !== 0 ? failure : undefined;
        finish(false, undefined, detail);
      });
      child.on("message", async (msg) => {
        if (done) return;
        if (msg?.type === "result" && !prompting && !received) {
          received = true;
          candidate = msg.value;
          return;
        }
        if (msg?.type === "login" && !prompting && !received && !failure) {
          // The child only reports this once it passes the secret to the
          // adapter. From here on a provider-startup claim cannot be trusted as
          // a pre-credential infrastructure fault.
          submitted = true;
          if (stage === "provider-startup") stage = "jira-redirect";
          return;
        }
        if (msg?.type === "stage" && !prompting && !received && !failure) {
          if (
            typeof msg.stage !== "string" ||
            !AUTH_STAGES.includes(msg.stage) ||
            (submitted && msg.stage === "provider-startup")
          ) {
            finish(false);
            return;
          }
          stage = msg.stage;
          return;
        }
        if (msg?.type === "failure" && !prompting && !received && !failure) {
          const detail = failureDetail(msg);
          if (!detail || (submitted && detail.stage === "provider-startup"))
            finish(false);
          else failure = detail;
          return;
        }
        if (msg?.type !== "otp" || prompting || received || failure) {
          finish(false);
          return;
        }
        stage = "otp-request";
        prompting = true;
        try {
          const value = await requestOtp(abort.signal);
          if (typeof value !== "string" || !/^\d{6,10}$/.test(value))
            throw error();
          prompting = false;
          send({ type: "otp", value });
        } catch {
          finish(false, undefined, { stage: "otp-request", reason: "otp" });
        }
      });
      timer = setTimeout(
        () => finish(false, undefined, { stage, reason: "timeout" }),
        timeoutMs
      );
      send({ type: "start", config });
    } catch {
      launchFailure();
    }
  });
}

async function providerChild() {
  let requested = false;
  function requestOtp() {
    if (requested) return Promise.reject(error());
    requested = true;
    return new Promise((resolve, reject) => {
      process.once("message", (msg) => {
        requested = false;
        if (msg?.type === "otp" && /^\d{6,10}$/.test(msg.value))
          resolve(msg.value);
        else reject(error());
      });
      process.send({ type: "otp" });
    });
  }
  // Startup and login failures leave as fixed codes; the child exits
  // abnormally so the parent can also require a completed child lifecycle.
  function report(detail) {
    if (!detail) process.exit(1);
    try {
      process.send({ type: "failure", diagnostic: detail }, () =>
        process.exit(1)
      );
    } catch {
      process.exit(1);
    }
  }
  let stage = "startup";
  process.once("disconnect", () => process.exit(1));
  process.once("message", async (msg) => {
    try {
      if (msg?.type !== "start") throw error();
      const { account, adapter, password, sha, settings } = msg.config;
      if (
        statSync(adapter).size > 1024 * 1024 ||
        statSync(password).size > 16384
      )
        throw startup("integrity");
      if (settings !== undefined && JSON.stringify(settings).length > 16384)
        throw startup("config");
      const bytes = readFileSync(adapter);
      if (
        bytes.length > 1024 * 1024 ||
        createHash("sha256").update(bytes).digest("hex") !== sha
      )
        throw startup("integrity");
      const secretBytes = readFileSync(password);
      if (secretBytes.length > 16384) throw startup("integrity");
      const secret = new TextDecoder("utf-8", { fatal: true })
        .decode(secretBytes)
        .replace(/\r?\n$/, "");
      if (!secret || /[\r\n\0]/.test(secret)) throw startup("config");
      const mod = await import(pathToFileURL(adapter).href);
      stage = "login";
      // Announce the transition before the secret is handed to the adapter.
      try {
        process.send({ type: "login" });
      } catch {}
      const inputs = {
        account,
        password: secret,
        requestOtp,
        settings,
        reportStage: (value) => {
          if (typeof value !== "string" || !AUTH_STAGES.includes(value)) return;
          try {
            process.send({ type: "stage", stage: value });
          } catch {}
        },
      };
      const ids = msg.config.wikiIds;
      if (ids !== undefined) {
        const htmlFallback = msg.config.htmlFallback === true;
        const pages = await mod.readWikiPages(ids, { ...inputs, htmlFallback });
        if (!Array.isArray(pages) || pages.length !== ids.length) throw error();
        const value = pages.map(({ id, title, storage, html }, i) => {
          if (
            htmlFallback &&
            id === ids[i] &&
            typeof title === "string" &&
            typeof html === "string" &&
            storage === undefined
          )
            return { id, title, html };
          if (
            id !== ids[i] ||
            typeof title !== "string" ||
            typeof storage !== "string"
          )
            throw error();
          return { id, title, storage };
        });
        process.send({ type: "result", value }, () => process.exit(0));
        return;
      }
      const result = await mod.login(inputs);
      if (
        result?.expiresAt !== undefined &&
        !Number.isSafeInteger(result.expiresAt)
      )
        throw error();
      process.send(
        {
          type: "result",
          value: { ...sessionValues(result), expiresAt: result.expiresAt },
        },
        () => process.exit(0)
      );
    } catch (failure) {
      // A second-party adapter's malformed detail is dropped by the same
      // allowlist the parent applies on reception. After credential submission
      // an adapter may not claim a pre-credential startup fault, because that
      // would restore paused renewal for a failed or uncertain login.
      const detail = authDiagnostic(failure?.detail);
      report(
        stage === "login"
          ? detail?.stage === "provider-startup"
            ? null
            : detail
          : {
              stage: "provider-startup",
              reason: detail?.reason ?? "startup",
            }
      );
    }
  });
}
if (
  process.argv[2] === "--provider-child" &&
  process.send &&
  realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))
)
  await providerChild();
