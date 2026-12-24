import { EXIT_CODES, REGISTRY, WORKFLOWS } from "./t-jira-registry.mjs";
import { MODES } from "./t-jira-bridge.mjs";

export function buildHelp(command) {
  if (command) {
    const spec = REGISTRY[command];
    const args = Object.entries(spec.options)
      .map(([k, s]) =>
        s.type === "flag"
          ? `[--${k}]`
          : s.required
            ? `--${k} <value>`
            : `[--${k} <value>]`
      )
      .join(" ");
    return {
      usage: `t-jira ${command}${args ? ` ${args}` : ""} [--json]`,
      instructions:
        "Validate offline via `validate --target-command <cmd> ...`. Plan writes with --op-id, then confirm once via `confirm`. On Unknown/Stale, run `status` then `resume`. From Dell add `--mode bridge` (installed launcher does this).",
      exit_codes: EXIT_CODES,
      modes: MODES,
      commands: { [command]: spec },
      workflows: WORKFLOWS.filter((w) => spec.workflows.includes(w.name)),
    };
  }
  return {
    usage: "t-jira <command> [options] [--json]",
    instructions: [
      "Jira CLI. Credentials stay on the host that runs it; help, workflows, and validate run offline without auth.",
      "1. Discover: `--help --json`, `<command> --help --json`, and `workflows`.",
      "2. Validate offline: `validate --target-command <cmd> ...` (or `validate --issue LEL-1 --fields summary`).",
      "3. Two-phase writes: plan with `--op-id`, inspect `AwaitingConfirmation`, confirm once via `confirm`.",
      "4. Recovery: never replay blindly; on interruption/Unknown/Stale run `status --op-id <id>` then `resume`.",
      "5. From Dell use `--mode bridge` (the installed launcher selects it). Keep the original `--op-id`; original JOBID recovery uses `--job-id <32hex>`.",
      "6. Managed HTTP: on Lenovo use `auth-login` for initial proof; an optional approved otp binding enables on-demand login. `auth-check` checks; `auth-close` pauses. `auth-login --confirm-legacy-pause` is the one-time confirmed recovery of a pre-upgrade pause (bridge or local); unconfirmed bridge login stays refused. See managed-http-login; no credentials through the bridge.",
      "7. Diagnostics: `doctor` checks binding, auth-check and a safe read; `readiness` adds definition-level standby readiness; `recover-session --plan` returns ordered safe actions without changing state. Recover BROKER_NOT_RUNNING/WORKER_EPOCH_CHANGED only on Lenovo through a pre-authorized local operator step, never from Dell, a queue job, a worker job or a scheduler.",
      "8. Routing exceptions: `t-jira routing --help --json` (delegates to `scripts/routing_guard.py`).",
    ].join("\n"),
    exit_codes: EXIT_CODES,
    modes: MODES,
    workflows: WORKFLOWS,
    commands: {
      ...REGISTRY,
      routing: {
        kind: "local",
        description:
          "Manage temporary routing exceptions via scripts/routing_guard.py (status, disable, enable).",
        constraints: [
          "Delegates directly to scripts/routing_guard.py; run `t-jira routing --help` or `t-jira routing --help --json` for subcommands and flags.",
        ],
        options: {},
        workflows: [],
      },
    },
  };
}

export function formatHumanHelp(h) {
  const lines = [h.usage, "", h.instructions, "", "Commands:"];
  for (const [name, spec] of Object.entries(h.commands)) {
    lines.push(`  ${name} [${spec.kind}]: ${spec.description}`);
    if (spec.constraints.length)
      lines.push(`    Constraints: ${spec.constraints.join("; ")}`);
    for (const [key, optSpec] of Object.entries(spec.options)) {
      const tags = [optSpec.type];
      if (optSpec.required) tags.push("required");
      if (optSpec.repeatable) tags.push("repeatable");
      if (optSpec.enum) tags.push(`enum:${optSpec.enum.join("|")}`);
      if (optSpec.default !== undefined)
        tags.push(`default:${JSON.stringify(optSpec.default)}`);
      lines.push(`    --${key} (${tags.join(", ")})  ${optSpec.description}`);
    }
  }
  if (h.workflows?.length) {
    lines.push("", "Workflows (run `t-jira workflows` for structured JSON):");
    for (const wf of h.workflows) {
      lines.push(`  ${wf.name}: ${wf.summary}`);
      for (const step of wf.steps) lines.push(`    - ${step}`);
    }
  }
  if (h.modes) {
    lines.push("", "Modes (--mode):");
    for (const [name, description] of Object.entries(h.modes.values))
      lines.push(`  ${name}: ${description}`);
    for (const [flag, description] of Object.entries(h.modes.recovery_flags))
      lines.push(`  ${flag}: ${description}`);
  }
  lines.push("", "Exit codes:");
  for (const [code, desc] of Object.entries(h.exit_codes))
    lines.push(`  ${code}  ${desc}`);
  return lines.join("\n");
}
