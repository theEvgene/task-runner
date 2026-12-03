"""Single metadata source of truth for t-lan CLI specs, derived help (human + JSON), and exit codes."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .workflows import BOUNDARY_RULES, INVOCATION_SPEC

# Strict ceiling keeps command surface <= 20 so Practice #5 (semantic discovery) is unnecessary.
MAX_COMMANDS_THRESHOLD = 20

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--target", "type": "string", "help": "Named or default queue target name"},
    {"name": "--config", "type": "string", "help": "Path to single-queue or named-target JSON config"},
    {"name": "--op-id", "type": "string", "help": "Operation ID for deterministic same-ID resume (4..64 chars)"},
    {"name": "--plan", "type": "boolean", "help": "Preview without mutating queue or state"},
    {"name": "--dry-run", "type": "boolean", "help": "Alias for --plan"},
    {"name": "--queue", "type": "string", "help": "Signed LAN bridge queue directory override"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path outside queue/share/repo"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"], "help": "Key file encoding"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Lenovo checkout/working directory binding"},
    {"name": "--expected-cwd", "type": "string", "help": "Signed expected working directory bound into job"},
    {"name": "--shared-dell-dir", "type": "string", "help": "Dell SMB share path override for key custody check"},
    {"name": "--shared-lenovo-dir", "type": "string", "help": "Lenovo SMB share path override for key custody check"},
    {"name": "--state-dir", "type": "string", "help": "Root directory for operation state journal"},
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
        "summary": "Prepare on Dell, submit one signed job over canonical bridge, and return MAC-verified bound result",
        "constraints": [
            "one_of: --command | --command-file | --argv-json",
            "packed compound commands (>600s, ;, &&, ||, multiline) refuse with actionable split guidance",
            "same --op-id resumes deterministically and never replays inconclusive prior submissions",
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
        "name": "status",
        "kind": "read",
        "supports_plan": False,
        "summary": "Non-blocking MAC-verified status readback for --op-id and/or --job-id (refuses tampered MAC by either ID)",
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
        "name": "validate",
        "kind": "local",
        "supports_plan": False,
        "summary": "Offline validation of --target-command options, syntax, and domain boundaries",
        "constraints": ["accepts options of --target-command (run, status, wait)"],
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
        "summary": "Run standalone on-demand offline fixture agent evals with optional baseline comparison",
        "options": [
            {"name": "--baseline", "type": "string", "help": "Existing baseline metrics JSON/JSONL file for comparison"},
            {"name": "--metrics-out", "type": "string", "help": "JSONL path to append eval metrics"},
        ],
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
        "0": "Success (MAC-verified completion or clean plan/validation/eval)",
        "1": "Verified terminal failure (non-zero worker exit or worker timeout/truncation)",
        "2": "Invalid CLI input, packed operation refused, boundary violation, or missing/mismatched config",
        "3": "Bridge wait timeout, unknown state, or inconclusive prior submission (never blind replay)",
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
        "description": "Standalone agent-first signed LAN bridge CLI for single-queue Dell-to-Lenovo short verified jobs, status, and deterministic same-ID resume.",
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
        "t-lan - Standalone Agent-First Signed LAN Bridge CLI (Dell <-> Signed Queue <-> Lenovo)",
        f"Invoke: {INVOCATION_SPEC['powershell_prefix']} <command> ...",
        "",
        "AGENT WORKFLOW GUIDE:",
        "  1. Short jobs only (<=600s); packed multi-action commands refuse with split guidance (one `t-lan run` per step).",
        "  2. Publication contents stay caller-owned; Jira stays with `t-jira`, Git/GitLab with `t-git`/`t-gitlab`.",
        "  3. On timeout/unknown/interrupted submit (exit 3), NEVER blindly replay; check original ID (`status`/`wait` with `--op-id` or `--job-id`).",
        "  4. Tampered/unverifiable queue envelopes refuse with exit 5 on both `--job-id` and `--op-id` lookups.",
        "  5. Validate offline (`validate --target-command ...`) or preview (`--plan`/`--dry-run`) before submitting.",
        "  6. Discover workflows: `& $py -X utf8 scripts/t-lan.py workflows`.",
        "  7. Standalone fixture eval: first run `--metrics-out <path.jsonl>`, then compare with `--baseline <path.jsonl>`.",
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
