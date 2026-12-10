// A trusted local provider runs in a separate process. Its stdout/stderr are
// discarded; the only supported protocol is local IPC with an explicit OTP prompt.
import { fork } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync, statSync, realpathSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { ManagedAuthError, sessionValues } from "./t-jira-auth-core.mjs";
import { helperEnv } from "./t-jira-auth-broker.mjs";
const error = () => new ManagedAuthError("JIRA_AUTH_LOGIN_FAILED", "Local login did not complete");

export function runProvider(config, requestOtp, { timeoutMs = 300000 } = {}) {
  return new Promise((resolve, reject) => {
    const abort = new AbortController();
    let child, timer, done = false, prompting = false, received = false, candidate;
    function finish(ok, value) {
      if (done) return;
      done = true; clearTimeout(timer); abort.abort();
      try { if (child?.connected) child.disconnect(); } catch {}
      try { if (child && child.exitCode === null && child.signalCode === null) child.kill(); } catch {}
      if (ok) resolve(value); else reject(error());
    }
    function send(value) {
      if (!done) child.send(value, e => { if (e) finish(false); });
    }
    try {
      child = fork(fileURLToPath(import.meta.url), ["--provider-child"], {
        stdio: ["ignore", "ignore", "ignore", "ipc"], execArgv: [], windowsHide: true, env: helperEnv(),
      });
      child.once("error", () => finish(false));
      child.once("exit", (code, signal) => finish(received && code === 0 && !signal, candidate));
      child.on("message", async msg => {
        if (done) return;
        if (msg?.type === "result" && !prompting && !received) {
          received = true; candidate = msg.value; return;
        }
        if (msg?.type !== "otp" || prompting || received) { finish(false); return; }
        prompting = true;
        try {
          const value = await requestOtp(abort.signal);
          if (typeof value !== "string" || !/^\d{6,10}$/.test(value)) throw error();
          prompting = false; send({ type: "otp", value });
        } catch { finish(false); }
      });
      timer = setTimeout(() => finish(false), timeoutMs);
      send({ type: "start", config });
    } catch { finish(false); }
  });
}

async function providerChild() {
  let requested = false;
  function requestOtp() {
    if (requested) return Promise.reject(error());
    requested = true;
    return new Promise((resolve, reject) => {
      process.once("message", msg => {
        requested = false;
        if (msg?.type === "otp" && /^\d{6,10}$/.test(msg.value)) resolve(msg.value);
        else reject(error());
      });
      process.send({ type: "otp" });
    });
  }
  process.once("disconnect", () => process.exit(1));
  process.once("message", async msg => {
    try {
      if (msg?.type !== "start") throw error();
      const { account, adapter, password, sha, settings } = msg.config;
      if (statSync(adapter).size > 1024 * 1024 || statSync(password).size > 16384) throw error();
      if (settings !== undefined && JSON.stringify(settings).length > 16384) throw error();
      const bytes = readFileSync(adapter);
      if (bytes.length > 1024 * 1024 || createHash("sha256").update(bytes).digest("hex") !== sha) throw error();
      const secretBytes = readFileSync(password);
      if (secretBytes.length > 16384) throw error();
      const secret = new TextDecoder("utf-8", { fatal: true }).decode(secretBytes).replace(/\r?\n$/, "");
      if (!secret || /[\r\n\0]/.test(secret)) throw error();
      const mod = await import(pathToFileURL(adapter).href);
      const result = await mod.login({ account, password: secret, requestOtp, settings });
      if (result?.expiresAt !== undefined && !Number.isSafeInteger(result.expiresAt)) throw error();
      process.send({ type: "result", value: { ...sessionValues(result), expiresAt: result.expiresAt } }, () => process.exit(0));
    } catch { process.exit(1); }
  });
}
if (process.argv[2] === "--provider-child" && process.send &&
    realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) await providerChild();
