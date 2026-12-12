import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";

export const CONFIG_SCHEMA = "task-runner/lan-bridge-config/1";

// Named Jira instances the Lenovo CLI accepts (`--instance jira3`). The
// canonical host stays the one operation contract pinned in
// docs/jira-protocol.md and scripts/jira_protocol/protocol.mjs; a short alias
// is never turned into a link host on its own.
export const NAMED_INSTANCES = Object.freeze({
  jira3: "jira3.tcsbank.ru",
});
const LOOPBACK_HOSTS = Object.freeze(["localhost", "127.0.0.1", "::1"]);

export class BridgeRouteError extends Error {
  constructor(
    code,
    message,
    { exitCode = 2, hint = null, details = null, nextActions = [] } = {}
  ) {
    super(message);
    this.name = "BridgeRouteError";
    this.bridge = true;
    this.code = code;
    this.exitCode = exitCode;
    this.hint = hint;
    this.details = details;
    this.nextActions = nextActions;
  }
}

export function defaultConfigPath(env = process.env) {
  const override = String(env.T_JIRA_BRIDGE_CONFIG ?? "").trim();
  if (override) return override;
  return join(homedir(), ".config", "task-runner", "lan-bridge.json");
}

function absolute(value, field, env) {
  const text = String(value ?? "").trim();
  if (!text) return "";
  const expanded = text.startsWith("~/")
    ? join(homedir(), text.slice(2))
    : text;
  if (!isAbsolute(expanded)) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `${field} must be an absolute path`,
      { details: { field }, hint: `Set ${field} in ${defaultConfigPath(env)}` }
    );
  }
  return expanded;
}

function positiveNumber(value, field, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  const number = Number(value);
  if (!Number.isFinite(number) || number <= 0) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `${field} must be a positive finite number`,
      { details: { field } }
    );
  }
  return number;
}

function boundedInteger(value, field, fallback, min, max) {
  if (value === undefined || value === null || value === "") return fallback;
  const number = Number(value);
  if (!Number.isInteger(number) || number < min || number > max) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `${field} must be an integer ${min}..${max}`,
      { details: { field } }
    );
  }
  return number;
}

function bareInstance(value, env) {
  const text = String(value ?? "").trim();
  if (!text) return "";
  const host = text.replace(/^https?:\/\//i, "").replace(/\/+$/, "");
  if (!host || /[/?#\s]/.test(host)) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      "jira_instance must be a bare host name, for example jira3.tcsbank.ru",
      { details: { field: "jira_instance" } }
    );
  }
  // A single-label value is a named instance, not a host. Only the names the
  // Lenovo CLI resolves to a canonical origin are accepted.
  if (!host.includes(".") && !LOOPBACK_HOSTS.includes(host.toLowerCase())) {
    if (!Object.hasOwn(NAMED_INSTANCES, host.toLowerCase())) {
      throw new BridgeRouteError(
        "bridge_config_invalid",
        `jira_instance ${host} is not a known Jira instance; use ${Object.keys(
          NAMED_INSTANCES
        ).join("|")} or a full host name`,
        { details: { field: "jira_instance" } }
      );
    }
  }
  return host;
}

export function loadBridgeConfig({ env = process.env } = {}) {
  const path = defaultConfigPath(env);
  if (!existsSync(path)) {
    throw new BridgeRouteError(
      "bridge_config_missing",
      `Signed LAN bridge settings not found: ${path}`,
      {
        hint: "Configure the shared lan-bridge.json (schema task-runner/lan-bridge-config/1) or run with --mode lenovo-local on Lenovo",
        details: { config_path: path },
      }
    );
  }
  let raw;
  try {
    raw = JSON.parse(readFileSync(path, "utf8").replace(/^\uFEFF/, ""));
  } catch (error) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `Cannot read ${path}: ${error.message}`,
      { details: { config_path: path } }
    );
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `Expected a JSON object in ${path}`,
      { details: { config_path: path } }
    );
  }
  if (raw.schema && raw.schema !== CONFIG_SCHEMA) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      `Unexpected schema in ${path}; expected ${CONFIG_SCHEMA}`,
      { details: { config_path: path } }
    );
  }

  const keyFormat = String(
    env.T_JIRA_KEY_FORMAT ?? raw.key_format ?? "raw"
  ).trim();
  if (!["raw", "base64"].includes(keyFormat)) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      "key_format must be exactly raw or base64",
      { details: { field: "key_format" } }
    );
  }

  const cfg = {
    config_path: path,
    queue_dir: absolute(env.T_JIRA_QUEUE ?? raw.queue_dir, "queue_dir", env),
    key_file: absolute(env.T_JIRA_KEY_FILE ?? raw.key_file, "key_file", env),
    key_format: keyFormat,
    dell_python: absolute(
      env.T_JIRA_DELL_PYTHON ?? raw.dell_python,
      "dell_python",
      env
    ),
    lenovo_jira_working_dir: absolute(
      env.T_JIRA_LENOVO_WORKING_DIR ?? raw.lenovo_jira_working_dir,
      "lenovo_jira_working_dir",
      env
    ),
    jira_instance: bareInstance(env.T_JIRA_INSTANCE ?? raw.jira_instance, env),
    shared_dell_dir: absolute(raw.shared_dell_dir, "shared_dell_dir", env),
    shared_lenovo_dir: absolute(
      raw.shared_lenovo_dir,
      "shared_lenovo_dir",
      env
    ),
    wait_seconds: positiveNumber(
      env.T_JIRA_BRIDGE_WAIT ?? raw.wait_seconds,
      "wait_seconds",
      600
    ),
    poll_seconds: positiveNumber(
      env.T_JIRA_BRIDGE_POLL ?? raw.poll_seconds,
      "poll_seconds",
      30
    ),
    status_probe_seconds: positiveNumber(
      env.T_JIRA_STATUS_PROBE ?? raw.status_probe_seconds,
      "status_probe_seconds",
      15
    ),
    job_timeout_seconds: boundedInteger(
      raw.job_timeout_seconds,
      "job_timeout_seconds",
      300,
      1,
      600
    ),
    use_default_job_timeout:
      raw.job_timeout_seconds == null || raw.job_timeout_seconds === "",
    max_output_bytes: boundedInteger(
      raw.max_output_bytes,
      "max_output_bytes",
      262144,
      1024,
      262144
    ),
  };

  const missing = [
    ["queue_dir", cfg.queue_dir],
    ["key_file", cfg.key_file],
    ["dell_python", cfg.dell_python],
    ["lenovo_jira_working_dir", cfg.lenovo_jira_working_dir],
    ["jira_instance", cfg.jira_instance],
  ]
    .filter(([, value]) => !value)
    .map(([name]) => name);
  if (missing.length) {
    throw new BridgeRouteError(
      "bridge_config_missing",
      `Signed LAN bridge settings are incomplete: ${missing.join(", ")}`,
      {
        hint: "Owner-provided values belong in the shared lan-bridge.json; never invent Jira hosts or Lenovo paths",
        details: { config_path: path, missing },
      }
    );
  }
  return cfg;
}

export function canonicalHost(instance) {
  const host = String(instance ?? "")
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/\/+$/, "")
    .toLowerCase();
  if (!host) return null;
  if (Object.hasOwn(NAMED_INSTANCES, host)) return NAMED_INSTANCES[host];
  if (host.includes(".") || LOOPBACK_HOSTS.includes(host)) return host;
  return null;
}

export function issueLink(instance, key) {
  const host = canonicalHost(instance);
  if (!host || !key) return null;
  return `https://${host}/browse/${encodeURIComponent(key)}`;
}

// The transport route that gives a signed job its identity. It is stored with
// the operating record and the job binding so a later call cannot silently
// publish the same operation to a different queue.
export function routeIdentity(cfg) {
  return {
    queue_dir: cfg.queue_dir,
    key_file: cfg.key_file,
    key_format: cfg.key_format,
    lenovo_jira_working_dir: cfg.lenovo_jira_working_dir,
  };
}

function samePath(a, b) {
  const fold = (value) => {
    const text = String(value ?? "").replace(/[\\/]+$/, "");
    return process.platform === "win32" ? text.toLowerCase() : text;
  };
  return fold(a) === fold(b);
}

export function sameRoute(a, b) {
  if (!a || !b) return false;
  return (
    samePath(a.queue_dir, b.queue_dir) &&
    samePath(a.key_file, b.key_file) &&
    String(a.key_format ?? "raw") === String(b.key_format ?? "raw") &&
    samePath(a.lenovo_jira_working_dir, b.lenovo_jira_working_dir)
  );
}

export function routeConfig(cfg, route) {
  if (!route) return cfg;
  return {
    ...cfg,
    queue_dir: route.queue_dir,
    key_file: route.key_file,
    key_format: route.key_format ?? cfg.key_format,
    lenovo_jira_working_dir:
      route.lenovo_jira_working_dir ?? cfg.lenovo_jira_working_dir,
  };
}
