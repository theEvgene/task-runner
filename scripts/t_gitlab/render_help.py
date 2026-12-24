"""Derived human and JSON help rendering from the CLI command specification."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .workflows import BRANCH_PUSH_COMMAND, INVOCATION_SPEC


def _common_for_command(spec: dict[str, Any]) -> list[dict[str, Any]]:
    from .spec import COMMON_OPTIONS

    if spec.get("supports_plan"):
        return list(COMMON_OPTIONS)
    return [o for o in COMMON_OPTIONS if o["name"] not in ("--plan", "--dry-run")]


def render_json_help(command: str | None = None) -> dict[str, Any]:
    from .spec import BRIDGE_TARGET_CONTRACT, COMMAND_SPECS, COMMON_OPTIONS, get_command_spec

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
            "program": "t-gitlab",
            "invocation": INVOCATION_SPEC,
            "command": spec,
            "common_options": _common_for_command(spec),
            "bridge_targets": BRIDGE_TARGET_CONTRACT,
            "exit_codes": _exit_code_table(),
        }
    return {
        "schema": SCHEMA_VERSION, "ok": True, "program": "t-gitlab", "invocation": INVOCATION_SPEC,
        "description": "Agent-first GitLab MR & CI CLI executing GitLab calls on Lenovo via dp glab over the signed LAN bridge.",
        "push_branch_without_mr": {"command": BRANCH_PUSH_COMMAND, "guide": "docs/dell-lan-branch.md"},
        "bridge_targets": BRIDGE_TARGET_CONTRACT,
        "command_count": len(COMMAND_SPECS), "commands": COMMAND_SPECS, "common_options": COMMON_OPTIONS, "exit_codes": _exit_code_table(),
    }


def _exit_code_table() -> dict[str, str]:
    return {
        "0": "Success (read complete or mutation verified via readback)",
        "1": "Blocked / verification mismatch (SHA drift, invalid line, auth 401/403)",
        "2": "Invalid CLI input, URL, or offline configuration refusal",
        "3": "Bridge wait timeout or unknown worker outcome (resume --op-id; never resubmit)",
        "4": "GitLab state conflict (409/422)",
        "5": "Mutation outcome uncertain after write attempt (reconcile via readback)",
        "6": "Incomplete pagination or GitLab diff/server truncation",
    }


def render_human_help(command: str | None = None) -> str:
    from .spec import BRIDGE_TARGET_CONTRACT, COMMAND_SPECS, get_command_spec

    if command:
        spec = get_command_spec(command)
        if spec is None:
            return f"Unknown command: {command}\nRun `{INVOCATION_SPEC['powershell_prefix']} --help` to see all commands."
        lines = [
            f"t-gitlab {spec['name']} - {spec['summary']}", "",
            f"Kind: {spec['kind']} | Supports --plan/--dry-run: {bool(spec.get('supports_plan'))}",
            f"Invoke: {INVOCATION_SPEC['powershell_prefix']} {spec['name']} ...",
            f"Windows cmd: {INVOCATION_SPEC['windows_cmd_prefix']} {spec['name']} ...",
        ]
        if spec.get("constraints"):
            lines.extend(["", "Constraints:", *[f"  - {c}" for c in spec["constraints"]]])
        lines.extend(["", "Options:", *[f"  {o['name']:<20} {o['type']}{' (required)' if o.get('required') else ''} - {o['help']}" for o in spec["options"]]])
        lines.extend(["", "Common options:", *[f"  {o['name']:<20} {o['type']} - {o['help']}" for o in _common_for_command(spec)]])
        lines.extend(["", f"Run `{INVOCATION_SPEC['powershell_prefix']} {spec['name']} --help --json` for machine schema."])
        return "\n".join(lines)

    lines = [
        "t-gitlab - Agent-First GitLab CLI (Dell <-> Signed LAN Bridge <-> Lenovo dp glab)",
        f"Invoke from any cwd via `skills/t-gitlab/scripts/resolve.ps1` (`{INVOCATION_SPEC['powershell_prefix']} <command> ...`).",
        "",
        f"Windows cmd: {INVOCATION_SPEC['windows_cmd_prefix']} <command> ...",
        "AGENT WORKFLOW GUIDE:",
        "  1. Auth runs ONLY on Lenovo (`dp glab api`); never pass tokens on Dell.",
        "  2. Validate offline (`validate --target-command <cmd> ...`) or preview (`--plan`/`--dry-run` on reads/writes).",
        "  3. Commands and `workflows` emit compact JSON (help emits text unless `--help --json`); next_actions <= 1 per kind.",
        "  4. Writes verify actual GitLab state via readback before returning ok=true; overview and MR edits surface diagnostics/unknowns.",
        "  5. On exit 3 or 5 (timeout/unknown), NEVER resubmit; inspect `status --op-id <id>` and run `resume --op-id <id>`.",
        "  6. Inline comments reuse `inline_positions` (--position/--position-file UTF-8) or added/context path/line.",
        "  7. Large outputs (`diff`, `discussions`, `job-log`, `overview` failed-job overflow) return chunk handles (`read-chunk`).",
        "  8. " + BRIDGE_TARGET_CONTRACT["selection"] + ".",
        "     " + BRIDGE_TARGET_CONTRACT["overrides"] + ".",
        "     " + BRIDGE_TARGET_CONTRACT["recovery"] + ".",
        f"  Push a branch without an MR: {BRANCH_PUSH_COMMAND} (docs/dell-lan-branch.md).",
        "",
        "COMMANDS:",
        *[f"  {s['name']:<16} [{s['kind']:<9}] {s['summary']}" for s in COMMAND_SPECS],
        "",
        "EXIT CODES:",
        *[f"  {k}  {v}" for k, v in _exit_code_table().items()],
        "",
        "Use `<command> --help` or `--help --json` for exact options and constraints.",
    ]
    return "\n".join(lines)
