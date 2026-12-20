// Read-only local auth readiness classification. It never creates a directory,
// lock or broker and never changes the stored session or profile.
import { createHash } from "node:crypto";
import { lstatSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { callSync, validAuthState } from "./t-jira-auth-broker.mjs";
import {
  MAX_STORE_BYTES,
  SESSION_FILE,
  decodeSession,
} from "./t-jira-auth-storage.mjs";

const digest = (data) => createHash("sha256").update(data).digest("hex");
const fileEpoch = (binding) => digest(`t-jira-auth-file-epoch/1\0${binding}`);

export function inspectSessionFile(profile, now = Date.now) {
  try {
    const clock = typeof now === "function" ? now : () => now;
    if (
      !profile ||
      !/^[0-9a-f]{64}$/.test(profile.binding ?? "") ||
      !Buffer.isBuffer(profile.key) ||
      profile.key.length !== 32
    )
      return "AUTH_INTERACTION_REQUIRED";
    const root =
      typeof profile.storeRoot === "string" ? profile.storeRoot : profile.root;
    const permitRoot = profile.root ?? root;
    if (typeof root !== "string" || typeof permitRoot !== "string")
      return "AUTH_INTERACTION_REQUIRED";
    const file = join(root, SESSION_FILE);
    const info = lstatSync(file);
    if (!info.isFile() || info.isSymbolicLink() || info.size > MAX_STORE_BYTES)
      return "AUTH_INTERACTION_REQUIRED";
    const value = decodeSession(readFileSync(file), profile.key);
    if (
      !value ||
      typeof value !== "object" ||
      Array.isArray(value) ||
      value.binding !== profile.binding
    )
      return "AUTH_INTERACTION_REQUIRED";
    if (value.epoch !== fileEpoch(profile.binding))
      return "WORKER_EPOCH_CHANGED";
    if (!Number.isSafeInteger(value.expiresAt))
      return "AUTH_INTERACTION_REQUIRED";
    if (value.expiresAt <= clock()) return "AUTH_EXPIRED";
    if (typeof value.id !== "string" || !value.id)
      return "AUTH_INTERACTION_REQUIRED";
    const marker = lstatSync(
      join(permitRoot, "session-valid-" + digest(value.id))
    );
    if (!marker.isFile() || marker.size !== 0)
      return "AUTH_INTERACTION_REQUIRED";
    const permits = readdirSync(permitRoot).filter((name) =>
      /^session-valid-[a-f0-9]{64}$/.test(name)
    );
    if (permits.length !== 1) return "AUTH_INTERACTION_REQUIRED";
    return "READY";
  } catch {
    return "AUTH_INTERACTION_REQUIRED";
  }
}

const loginLockPresent = (profile) => {
  if (typeof profile?.root !== "string") return false;
  try {
    return lstatSync(join(profile.root, "login.lock")).isFile();
  } catch {
    return false;
  }
};

// Map one local managed-auth failure onto the fixed readiness vocabulary.
// Already-classified broker/local errors keep their attached state.
export function classifyLocalAuthError(
  error,
  { profile, now = Date.now } = {}
) {
  if (validAuthState(error?.state)) return error.state;
  switch (error?.code) {
    case "JIRA_AUTH_BUSY":
      return "AUTH_BUSY";
    case "JIRA_AUTH_WORKER_CHANGED":
      return "WORKER_EPOCH_CHANGED";
    case "JIRA_AUTH_PAUSED":
      return "AUTH_INTERACTION_REQUIRED";
    case "JIRA_AUTH_LOGIN_FAILED":
      return ["request", "timeout"].includes(error.reason)
        ? "NETWORK_UNAVAILABLE"
        : "AUTH_INTERACTION_REQUIRED";
    case "JIRA_AUTH_PROVIDER_RESULT":
      return "AUTH_INTERACTION_REQUIRED";
    case "JIRA_AUTH_REQUIRED":
      if (error.stage === "proof")
        return ["request", "timeout"].includes(error.reason)
          ? "NETWORK_UNAVAILABLE"
          : "AUTH_EXPIRED";
      if (loginLockPresent(profile)) return "AUTH_BUSY";
      return inspectSessionFile(profile, now);
    default:
      return null;
  }
}

// Attach readiness metadata to an existing successful check receipt while
// keeping the manager's established fields and API unchanged.
export function localReadiness(receipt, profile) {
  const broker = localBrokerState(profile);
  return {
    ...receipt,
    state: "READY",
    ready: true,
    brokerState: broker.state,
    brokerRunning: broker.running,
  };
}

// Probe the legacy loopback broker with the existing sanitized local client.
// A closed loopback port is BROKER_NOT_RUNNING; no broker is launched here.
export function localBrokerState(profile) {
  try {
    if (
      !Buffer.isBuffer(profile?.key) ||
      !Number.isInteger(profile?.c?.brokerPort)
    )
      return {
        running: false,
        state: "BROKER_NOT_RUNNING",
        authenticated: false,
        standby: false,
      };
    const reply = callSync(profile.key, profile.c.brokerPort, {
      action: "diagnose",
    });
    if (!validAuthState(reply.state))
      return {
        running: true,
        state: "AUTH_INTERACTION_REQUIRED",
        authenticated: false,
        standby: reply.standby === true,
      };
    return {
      running: true,
      state: reply.state,
      authenticated: reply.authenticated === true,
      standby: reply.standby === true,
    };
  } catch (error) {
    const state = validAuthState(error?.state)
      ? error.state
      : "AUTH_INTERACTION_REQUIRED";
    return {
      running: state !== "BROKER_NOT_RUNNING",
      state,
      authenticated: false,
      standby: false,
    };
  }
}
