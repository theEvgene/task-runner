export const MODES = Object.freeze({
  default: "lenovo-local",
  values: {
    "lenovo-local":
      "Run locally on Lenovo. Spirit reads use the worker profile; legacy operations require explicitly provisioned Lenovo environment credentials (see docs/jira-protocol.md).",
    bridge:
      "Run the installed Jira CLI on Lenovo through the signed LAN queue. Requires lan-bridge.json with lenovo_jira_working_dir and jira_instance.",
    auto: "Use lenovo-local with explicit T_JIRA_LOCAL=1 or loopback fixture mode; otherwise require the signed bridge.",
  },
  recovery_flags: {
    "--job-id":
      "32-hex signed job id; re-read the original job instead of submitting",
  },
});

export function transportError(
  code,
  message,
  { exitCode = 2, hint = null, details = null, nextActions = [] } = {}
) {
  const error = new Error(message);
  error.bridge = true;
  error.code = code;
  error.exitCode = exitCode;
  error.hint = hint;
  error.details = details;
  error.nextActions = nextActions;
  return error;
}

export function parseTransportFlags(rawArgs) {
  const modes = Object.keys(MODES.values);
  const args = [];
  let mode = MODES.default;
  let jobId = null;
  let sawMode = false;
  let sawJob = false;
  for (let i = 0; i < rawArgs.length; i += 1) {
    const token = rawArgs[i];
    if (token !== "--mode" && token !== "--job-id") {
      args.push(token);
      continue;
    }
    const value = rawArgs[i + 1];
    if (value === undefined || String(value).startsWith("--"))
      throw transportError(
        "invalid_transport_flag",
        `Missing value for ${token}`
      );
    i += 1;
    if (token === "--mode") {
      if (sawMode)
        throw transportError(
          "invalid_transport_flag",
          `Duplicate option ${token}`
        );
      sawMode = true;
      if (!modes.includes(value))
        throw transportError(
          "invalid_transport_flag",
          `--mode must be one of ${modes.join("|")}`,
          { details: { mode: value } }
        );
      mode = value;
    } else {
      if (sawJob)
        throw transportError(
          "invalid_transport_flag",
          `Duplicate option ${token}`
        );
      sawJob = true;
      if (!/^[0-9a-f]{32}$/.test(value))
        throw transportError(
          "invalid_transport_flag",
          "--job-id must be a 32-hex signed job id",
          { details: { job_id: value } }
        );
      jobId = value;
    }
  }
  return { mode, jobId, args };
}

export function effectiveMode(mode, env = process.env) {
  if (mode && mode !== "auto") return mode;
  if (env.T_JIRA_LOCAL === "1" || env.JIRA_PROTOCOL_TEST_MODE === "1")
    return "lenovo-local";
  // Credential presence is not a host identity. Missing bridge settings must
  // produce the existing configuration error, not fall back to local Jira.
  return "bridge";
}

export async function loadBridgeRuntime() {
  try {
    const [config, argv, route] = await Promise.all([
      import("./t_jira/bridge-config.mjs"),
      import("./t_jira/bridge-argv.mjs"),
      import("./t_jira/bridge-route.mjs"),
    ]);
    return {
      loadBridgeConfig: config.loadBridgeConfig,
      dellChunkDir: argv.dellChunkDir,
      routeBridgeCommand: route.routeBridgeCommand,
    };
  } catch (error) {
    if (error?.code === "ERR_MODULE_NOT_FOUND")
      throw transportError(
        "bridge_runtime_missing",
        "The installed t-jira runtime has no Dell bridge modules",
        {
          hint: "Use the installed skill junction to a task-runner checkout, or run on Lenovo with --mode lenovo-local",
          details: { module: error.message },
        }
      );
    throw error;
  }
}
