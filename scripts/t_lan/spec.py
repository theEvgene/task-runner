"""Single metadata source of truth for t-lan CLI specs, derived help (human + JSON), and exit codes."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .workflows import BOUNDARY_RULES, INVOCATION_SPEC

# Strict ceiling keeps command surface <= 20 so Practice #5 (semantic discovery) is unnecessary.
MAX_COMMANDS_THRESHOLD = 20

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--target", "type": "string", "help": "Configured isolated queue/worker target name"},
    {"name": "--config", "type": "string", "help": "Path to single-target or multi-target JSON config"},
    {"name": "--op-id", "type": "string", "help": "Operation ID for idempotent resume (4..64 chars)"},
    {"name": "--plan", "type": "boolean", "help": "Preview without mutating queue or worker processes"},
    {"name": "--dry-run", "type": "boolean", "help": "Alias for --plan"},
    {"name": "--queue", "type": "string", "help": "Target signed LAN bridge queue directory override"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path outside queue/share/repo"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"], "help": "Key file encoding"},
    {"name": "--lenovo-python", "type": "string", "help": "Lenovo Python executable path"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Lenovo checkout/working directory binding"},
    {"name": "--expected-cwd", "type": "string", "help": "Signed expected working directory bound into job"},
    {"name": "--worker-config", "type": "string", "help": "Lenovo worker launch JSON config path"},
    {"name": "--shared-dell-dir", "type": "string", "help": "Dell SMB share path override"},
    {"name": "--shared-lenovo-dir", "type": "string", "help": "Lenovo SMB share path override"},
    {"name": "--state-dir", "type": "string", "help": "Root directory for target-isolated state store"},
    {"name": "--log-file", "type": "string", "help": "JSONL invocation log path override"},
    {"name": "--wait", "type": "float", "help": "Total result wait timeout in seconds"},
    {"name": "--poll", "type": "float", "help": "Result polling interval in seconds"},
    {"name": "--job-timeout", "type": "integer", "help": "Per-job execution cap (1..600s)"},
    {"name": "--max-output", "type": "integer", "help": "Worker max stdout/stderr bytes (1..262144)"},
]

COMMAND_SPECS: list[dict[str, Any]] = [
    {
        "name": "run",
        "kind": "write",
        "supports_plan": True,
        "summary": "Submit one short job over signed bridge and return MAC-verified result (split guard enforced)",
        "constraints": [
            "one_of: --command | --command-file | --argv-json",
            "packed compound commands (>600s, ;, &&, ||, multiline) refuse with actionable split guidance",
            "Git/GitLab routes stay with t-git/t-gitlab; Jira routes stay with t-jira",
        ],
        "options": [
            {"name": "--command", "type": "string", "help": "Single short command string"},
            {"name": "--command-file", "type": "string", "help": "UTF-8 file containing single short command"},
            {"name": "--argv-json", "type": "string", "help": "JSON array of argv strings rendered safely for transport"},
            {"name": "--dialect", "type": "string", "choices": ["powershell", "cmd"], "default": "powershell", "help": "Explicit target shell dialect"},
            {"name": "--cwd", "type": "string", "help": "Execution working directory on Lenovo"},
            {"name": "--timeout", "type": "integer", "help": "Short-job timeout in seconds (1..600)"},
            {"name": "--return-file", "type": "string_list", "help": "Optional relative file to return in result envelope"},
            {"name": "--claim", "type": "string_list", "help": "Optional managed-write reservation footprint"},
        ],
    },
    {
        "name": "pipeline",
        "kind": "write",
        "supports_plan": True,
        "summary": "Execute ordered caller-owned short steps with per-step verification, halting on failure or unknown",
        "constraints": ["one_of: --steps-file | --steps-json", "publication contents stay caller-owned"],
        "options": [
            {"name": "--steps-file", "type": "string", "help": "JSON file declaring ordered short steps and depends_on"},
            {"name": "--steps-json", "type": "string", "help": "Inline JSON step list (or {steps: [...]})"},
        ],
    },
    {
        "name": "status",
        "kind": "read",
        "supports_plan": False,
        "summary": "Non-blocking readback for target-scoped --op-id and/or --job-id (no duplicate submit)",
        "constraints": ["at_least_one_of: --op-id | --job-id"],
        "options": [
            {"name": "--job-id", "type": "string", "help": "32-lowercase-hex signed bridge job ID"},
        ],
    },
    {
        "name": "wait",
        "kind": "read",
        "supports_plan": True,
        "summary": "Wait across bounded windows for existing --op-id or --job-id without resubmitting",
        "constraints": ["requires existing --op-id with job_id or explicit --job-id"],
        "options": [
            {"name": "--job-id", "type": "string", "help": "32-lowercase-hex signed bridge job ID"},
        ],
    },
    {
        "name": "diagnose",
        "kind": "read",
        "supports_plan": False,
        "summary": "Non-mutating multi-queue diagnostics; pass --target <T> --via <secondary> for Lenovo host PIDs",
        "constraints": ["--via requires --target <T> and cannot be combined with --all-targets"],
        "options": [
            {"name": "--all-targets", "type": "boolean", "help": "Inspect every target in config even when --target is not passed"},
            {"name": "--via", "type": "string", "help": "Healthy secondary target used as signed relay for Lenovo-local PID diagnostics"},
        ],
    },
    {
        "name": "recover",
        "kind": "reconcile",
        "supports_plan": True,
        "summary": "Unknown-first target-constrained recovery checking original job first, preserving live locks",
        "constraints": [
            "at_least_one_of: --op-id | --job-id",
            "requires --settle-crash to seal crash-abandoned claim",
            "pass --via <secondary> from Dell so Lenovo PID checks and settlement execute on the target host",
        ],
        "options": [
            {"name": "--job-id", "type": "string", "help": "32-lowercase-hex job ID on configured target"},
            {"name": "--settle-crash", "type": "boolean", "help": "Seal lenovo-job-reconciliation/2 when owner dead and tree absent"},
            {"name": "--via", "type": "string", "help": "Healthy secondary target used as signed relay for Lenovo-local recovery"},
        ],
    },
    {
        "name": "worker-start",
        "kind": "write",
        "supports_plan": True,
        "summary": "Start or adopt target worker via Lenovo host launcher (process_started only, queue not verified)",
        "constraints": ["requires local Lenovo execution authority or explicit --via <secondary> out-of-Job-Object launcher"],
        "options": [
            {"name": "--via", "type": "string", "help": "Healthy secondary target relaying to preconfigured Lenovo host launcher"},
        ],
    },
    {
        "name": "canary",
        "kind": "write",
        "supports_plan": True,
        "summary": "Submit bound signed canary job to prove target queue accepts and executes work",
        "options": [
            {"name": "--dialect", "type": "string", "choices": ["powershell", "cmd"], "default": "powershell", "help": "Canary shell dialect"},
        ],
    },
    {
        "name": "worker-verify",
        "kind": "write",
        "supports_plan": True,
        "summary": "Launch target worker (via Lenovo host launcher) and run signed canary, keeping launch vs queue distinct",
        "constraints": ["pass --via <secondary> from Dell to trigger Lenovo out-of-Job-Object launch before bound canary"],
        "options": [
            {"name": "--dialect", "type": "string", "choices": ["powershell", "cmd"], "default": "powershell", "help": "Canary shell dialect"},
            {"name": "--via", "type": "string", "help": "Healthy secondary target relaying to preconfigured Lenovo host launcher"},
        ],
    },
    {
        "name": "targets",
        "kind": "read",
        "supports_plan": False,
        "summary": "List configured queue targets and their isolated bindings without touching queues",
        "options": [],
    },
    {
        "name": "validate",
        "kind": "local",
        "supports_plan": False,
        "summary": "Offline validation of --target-command options, packing guard, and domain boundaries",
        "constraints": ["accepts options of --target-command"],
        "options": [
            {"name": "--target-command", "type": "string", "required": True, "help": "Subcommand to validate offline"},
        ],
    },
    {
        "name": "workflows",
        "kind": "local",
        "supports_plan": False,
        "summary": "Show deterministic workflow examples and Git/Jira ownership boundaries",
        "options": [],
    },
    {
        "name": "eval",
        "kind": "local",
        "supports_plan": False,
        "summary": "Run standalone on-demand offline fixture agent evals with baseline comparison",
        "options": [
            {"name": "--baseline", "type": "string", "help": "Baseline metrics JSON/JSONL file for comparison"},
            {"name": "--metrics-out", "type": "string", "help": "JSONL path to append eval metrics"},
        ],
    },
    {
        "name": "routing",
        "kind": "local",
        "supports_plan": False,
        "summary": "Manage temporary exact-command routing exceptions for gitlab and jira (requires --user-authorized)",
        "constraints": ["pass subcommand: disable | status | enable", "use `t-lan routing --help --json` for schema"],
        "options": [],
    },
]

assert len(COMMAND_SPECS) <= MAX_COMMANDS_THRESHOLD


def get_command_spec(name: str) -> dict[str, Any] | None:
    for item in COMMAND_SPECS:
        if item["name"] == name:
            return item
    return None


def _common_for_command(spec: dict[str, Any]) -> list[dict[str, Any]]:
    if spec.get("supports_plan"):
        return list(COMMON_OPTIONS)
    return [o for o in COMMON_OPTIONS if o["name"] not in ("--plan", "--dry-run")]


def exit_code_table() -> dict[str, str]:
    return {
        "0": "Success (verified completion, ready launch, or clean recovery/diagnostic)",
        "1": "Verified terminal failure (non-zero worker exit, timeout on worker, or dependency stop)",
        "2": "Invalid CLI input, packed operation refused, boundary violation, or missing/mismatched config",
        "3": "Bridge wait timeout, unknown worker state, or active lock preventing settlement (never blind replay)",
        "4": "State/file lock contention or conflict",
        "5": "Refused tampered/unverifiable envelope or invalid MAC",
    }


def render_json_help(command: str | None = None) -> dict[str, Any]:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "error": {"code": "unknown_command", "message": f"Unknown command: {command}"},
            }
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "program": "t-lan",
            "invocation": INVOCATION_SPEC,
            "command": spec,
            "common_options": _common_for_command(spec),
            "exit_codes": exit_code_table(),
        }
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "program": "t-lan",
        "invocation": INVOCATION_SPEC,
        "boundaries": BOUNDARY_RULES,
        "description": "Agent-first signed LAN bridge CLI for short verified jobs, isolated queues, crash recovery, and canary-proven worker launch.",
        "command_count": len(COMMAND_SPECS),
        "commands": COMMAND_SPECS,
        "common_options": COMMON_OPTIONS,
        "exit_codes": exit_code_table(),
    }


def render_human_help(command: str | None = None) -> str:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return f"Unknown command: {command}\nRun `{INVOCATION_SPEC['powershell_prefix']} --help` to see all commands."
        lines = [
            f"t-lan {spec['name']} - {spec['summary']}",
            "",
            f"Kind: {spec['kind']} | Supports --plan/--dry-run: {bool(spec.get('supports_plan'))}",
            f"Invoke: {INVOCATION_SPEC['powershell_prefix']} {spec['name']} ...",
        ]
        if spec.get("constraints"):
            lines.extend(["", "Constraints:", *[f"  - {c}" for c in spec["constraints"]]])
        if spec.get("options"):
            lines.extend(
                [
                    "",
                    "Options:",
                    *[f"  {o['name']:<20} {o['type']}{' (required)' if o.get('required') else ''} - {o['help']}" for o in spec["options"]],
                ]
            )
        lines.extend(
            [
                "",
                "Common options:",
                *[f"  {o['name']:<20} {o['type']} - {o['help']}" for o in _common_for_command(spec)],
                "",
                f"Run `{INVOCATION_SPEC['powershell_prefix']} {spec['name']} --help --json` for machine schema.",
            ]
        )
        return "\n".join(lines)

    lines = [
        "t-lan - Agent-First Signed LAN Bridge CLI (Dell <-> Signed Queue <-> Lenovo)",
        f"Invoke: {INVOCATION_SPEC['powershell_prefix']} <command> ...",
        "",
        "AGENT WORKFLOW GUIDE:",
        "  1. Short jobs only (<=600s); packed multi-action commands refuse with split guidance (`t-lan pipeline`).",
        "  2. Publication contents stay caller-owned; Jira stays with `t-jira`, Git/GitLab with `t-git`/`t-gitlab`.",
        "  3. Two+ queues stay isolated per `--target`; a stalled peer never blocks diagnosing/recovering another.",
        "  4. On timeout/unknown (exit 3), NEVER blindly replay; check original ID (`status`/`wait`/`recover`).",
        "  5. Dell never observes Lenovo PIDs or launches workers locally; pass `--via <secondary>` on `diagnose`/`recover`/`worker-start`/`worker-verify` to relay through a healthy secondary to Lenovo (outside the secondary Job Object).",
        "  6. `worker-start` confirms `process_started` only; run `canary` (or `worker-verify --via <secondary>`) to prove `queue_verified`.",
        "  7. Validate offline (`validate --target-command ...`) or preview (`--plan`/`--dry-run`) before mutating.",
        "  8. Standalone fixture eval: `& $py -X utf8 scripts/t-lan.py eval --metrics-out <path.jsonl>`.",
        "",
        "COMMANDS:",
        *[f"  {s['name']:<16} [{s['kind']:<9}] {s['summary']}" for s in COMMAND_SPECS],
        "",
        "EXIT CODES:",
        *[f"  {k}  {v}" for k, v in exit_code_table().items()],
        "",
        "Use `<command> --help` or `--help --json` for machine schemas and constraints.",
    ]
    return "\n".join(lines)
