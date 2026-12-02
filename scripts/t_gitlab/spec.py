"""Single source of truth for CLI specification, derived help (human + JSON), and workflows."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .workflows import BRANCH_PUSH_COMMAND, INVOCATION_SPEC, render_workflows

MAX_COMMANDS_THRESHOLD = 23

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--mode", "type": "string", "choices": ["auto", "bridge", "lenovo-local"], "default": "auto", "help": "Host mode"},
    {"name": "--op-id", "type": "string", "help": "Operation ID for idempotent resume"},
    {"name": "--plan", "type": "boolean", "help": "Dry-run plan (read/write commands only)"},
    {"name": "--dry-run", "type": "boolean", "help": "Alias for --plan (read/write commands only)"},
    {"name": "--queue", "type": "string", "help": "Signed LAN bridge queue dir"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"], "default": None, "help": "Key encoding"},
    {"name": "--lenovo-python", "type": "string", "help": "Lenovo Python path"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Lenovo repo path"},
    {"name": "--shared-dell-dir", "type": "string", "help": "Dell SMB share path"},
    {"name": "--shared-lenovo-dir", "type": "string", "help": "Lenovo SMB share path"},
    {"name": "--chunk-dir", "type": "string", "help": "Chunk dir override"},
    {"name": "--state-dir", "type": "string", "help": "State dir override"},
    {"name": "--log-file", "type": "string", "help": "JSONL log path override"},
    {"name": "--config", "type": "string", "help": "lan-bridge.json path"},
    {"name": "--wait", "type": "float", "help": "Wait timeout (s)"},
    {"name": "--poll", "type": "float", "help": "Poll interval (s)"},
    {"name": "--job-timeout", "type": "integer", "help": "Worker timeout (1..600s)"},
]

COMMAND_SPECS: list[dict[str, Any]] = [
    {
        "name": "apply-commit", "kind": "write", "supports_plan": True,
        "summary": "Apply one local commit to an open MR source branch and verify its new head",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--commit", "type": "string", "required": True, "help": "One local commit revision"},
        ],
    },
    {
        "name": "source-identity", "kind": "read", "supports_plan": True,
        "summary": "Prove the open MR source project, branch and head",
        "options": [{"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"}],
    },
    {
        "name": "overview",
        "kind": "read",
        "supports_plan": True,
        "summary": "Compact MR summary, approvals, current-SHA pipeline, and bounded failed job IDs",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "diff",
        "kind": "read",
        "supports_plan": True,
        "summary": "Fetch full paginated MR diff with server-limit checks and chunk handle",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "discussions",
        "kind": "read",
        "supports_plan": True,
        "summary": "Read all or unresolved MR discussion threads (humans + bots, optional system notes)",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--discussion-id", "type": "string", "help": "Target discussion ID"},
            {"name": "--note-id", "type": "string", "help": "Target note ID"},
            {"name": "--unresolved", "type": "boolean", "help": "Only unresolved discussions (full threads kept)"},
            {"name": "--include-system", "type": "boolean", "help": "Include GitLab system activity notes"},
        ],
    },
    {
        "name": "reply",
        "kind": "write",
        "supports_plan": True,
        "summary": "Reply from active account into any author's open discussion with readback check",
        "constraints": ["exactly_one_of: --body | --body-file"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--discussion-id", "type": "string", "required": True, "help": "Target discussion ID"},
            {"name": "--body", "type": "string", "help": "Reply markdown text"},
            {"name": "--body-file", "type": "string", "help": "UTF-8 file with reply markdown text"},
            {"name": "--allow-resolved", "type": "boolean", "help": "Allow replying to an already resolved thread"},
        ],
    },
    {
        "name": "resolve",
        "kind": "write",
        "supports_plan": True,
        "summary": "Resolve or unresolve a discussion thread with readback confirmation",
        "constraints": ["mutually_exclusive: --resolved | --unresolve (default: --resolved)"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--discussion-id", "type": "string", "required": True, "help": "Target discussion ID"},
            {"name": "--resolved", "type": "boolean", "help": "Mark discussion resolved"},
            {"name": "--unresolve", "type": "boolean", "help": "Reopen discussion"},
        ],
    },
    {
        "name": "comment-line",
        "kind": "write",
        "supports_plan": True,
        "summary": "Publish inline review comment on existing added/context line via ready position or path/line",
        "constraints": [
            "exactly_one_of: --body | --body-file",
            "one_of: (--position | --position-file | --position-b64) OR (--path + --new-line + --expected-sha)",
        ],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--position", "type": "string", "help": "Ready-made inline position JSON emitted by diff chunks"},
            {"name": "--position-file", "type": "string", "help": "UTF-8 JSON file containing ready-made inline position"},
            {"name": "--position-b64", "type": "string", "help": "Base64url inline position JSON"},
            {"name": "--path", "type": "string", "help": "New-side file path in MR diff (when --position/--position-file omitted)"},
            {"name": "--new-line", "type": "integer", "help": "1-based new-side line number (when --position/--position-file omitted)"},
            {"name": "--expected-sha", "type": "string", "help": "Expected 40-hex MR head SHA (when --position/--position-file omitted)"},
            {"name": "--body", "type": "string", "help": "Comment markdown text"},
            {"name": "--body-file", "type": "string", "help": "UTF-8 file with comment markdown text"},
        ],
    },
    {
        "name": "create-mr",
        "kind": "write",
        "supports_plan": True,
        "summary": "Create Draft/Ready MR checking expected SHA, squash, remove-source-branch, or report existing diff",
        "constraints": [
            "exactly_one_of: --title | --title-file",
            "mutually_exclusive: --description | --description-file",
            "mutually_exclusive: --draft | --ready (default: --ready)",
        ],
        "options": [
            {"name": "--host", "type": "string", "required": True, "help": "GitLab hostname"},
            {"name": "--project", "type": "string", "required": True, "help": "GitLab group/project path"},
            {"name": "--source-branch", "type": "string", "required": True, "help": "Pushed source branch name"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Expected 40-hex pushed branch commit SHA"},
            {"name": "--title", "type": "string", "help": "MR title"},
            {"name": "--title-file", "type": "string", "help": "UTF-8 file containing MR title"},
            {"name": "--description", "type": "string", "help": "MR description markdown"},
            {"name": "--description-file", "type": "string", "help": "UTF-8 file containing MR description"},
            {"name": "--target-branch", "type": "string", "help": "Target branch (defaults to project default_branch)"},
            {"name": "--draft", "type": "boolean", "help": "Create as Draft MR"},
            {"name": "--ready", "type": "boolean", "help": "Create as Ready MR (default)"},
        ],
    },
    {
        "name": "set-draft",
        "kind": "write",
        "supports_plan": True,
        "summary": "Toggle an existing MR between Draft and Ready with readback verification",
        "constraints": ["exactly_one_of: --draft | --ready"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--draft", "type": "boolean", "help": "Convert MR to Draft"},
            {"name": "--ready", "type": "boolean", "help": "Mark MR Ready (non-draft)"},
        ],
    },
    {
        "name": "close-mr",
        "kind": "write",
        "supports_plan": True,
        "summary": "Close an open MR immediately (no second confirmation) and verify state",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "append-image",
        "kind": "write",
        "supports_plan": True,
        "summary": "Upload image from calling host and append markdown link to end of actual MR description",
        "constraints": ["mutually_exclusive: --alt | --alt-file"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--image-file", "type": "string", "required": True, "help": "Path to image file"},
            {"name": "--alt", "type": "string", "help": "Optional markdown alt text"},
            {"name": "--alt-file", "type": "string", "help": "UTF-8 file containing markdown alt text"},
        ],
    },
    {
        "name": "rebase",
        "kind": "write",
        "supports_plan": True,
        "summary": "Rebase MR onto latest commit on its existing target branch with ancestry and head verification",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "help": "Optional expected 40-hex MR head SHA before rebasing"},
        ],
    },
    {
        "name": "approve",
        "kind": "write",
        "supports_plan": True,
        "summary": "Approve MR checking active account identity and reviewed --expected-sha",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Reviewed 40-hex MR head SHA"},
        ],
    },
    {
        "name": "job-log",
        "kind": "read",
        "supports_plan": True,
        "summary": "Fetch raw job trace with current-MR SHA pin (--url) or historical project scope, ANSI stripping, secret redaction, and chunks",
        "constraints": ["scope: --url (pins current MR head SHA) OR (--host + --project; unpinned unless --expected-sha given)"],
        "options": [
            {"name": "--job-id", "type": "integer", "required": True, "help": "Numeric CI job ID"},
            {"name": "--url", "type": "string", "help": "MR URL (always pins job commit against current MR head SHA)"},
            {"name": "--host", "type": "string", "help": "GitLab host (historical/project-only mode when --url omitted)"},
            {"name": "--project", "type": "string", "help": "GitLab project path (historical/project-only mode when --url omitted)"},
            {"name": "--expected-sha", "type": "string", "help": "Explicit 40-hex SHA to require (must also match MR head when --url passed)"},
            {"name": "--attempt-summary", "type": "boolean", "help": "Summarize Playwright list-reporter attempt evidence"},
        ],
    },
    {
        "name": "job-retry",
        "kind": "write",
        "supports_plan": True,
        "summary": "Retry a failed CI job (MR/SHA-pinned when --url passed) and confirm new attempt",
        "constraints": ["scope: --url (pins exact MR, current SHA, and pipeline) OR (--host + --project)"],
        "options": [
            {"name": "--job-id", "type": "integer", "required": True, "help": "Numeric CI job ID to retry"},
            {"name": "--url", "type": "string", "help": "MR URL pinning exact MR, current SHA, and pipeline"},
            {"name": "--host", "type": "string", "help": "GitLab host (project-only mode when --url is omitted)"},
            {"name": "--project", "type": "string", "help": "GitLab project path (project-only mode when --url is omitted)"},
        ],
    },
    {
        "name": "pipeline-verify",
        "kind": "read",
        "supports_plan": True,
        "summary": "Strict SHA + required-check-profile pipeline verdict (no inference, newest attempt wins)",
        "constraints": ["requires --profile-file with pipeline-observer-checks/1 JSON declaring at least one required check"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Expected 40-hex MR head SHA"},
            {"name": "--profile-file", "type": "string", "required": True, "help": "Required-check profile JSON path (pipeline-observer-checks/1)"},
            {"name": "--profile-sha256", "type": "string", "help": "Verify exact profile bytes; set automatically by the Dell bridge"},
            {"name": "--max-polls", "type": "integer", "help": "Maximum observations (1-60)"},
            {"name": "--interval-seconds", "type": "integer", "help": "Seconds between observations (0-60)"},
        ],
    },
    {
        "name": "read-chunk",
        "kind": "local",
        "supports_plan": False,
        "summary": "Read one chunk of a previous large diff, discussions, overview, or job-log response",
        "options": [
            {"name": "--handle", "type": "string", "required": True, "help": "Chunk handle from prior response"},
            {"name": "--chunk", "type": "integer", "required": True, "help": "1-based chunk index"},
        ],
    },
    {
        "name": "validate",
        "kind": "local",
        "supports_plan": False,
        "summary": "Offline validation of target subcommand arguments and inputs without queue or GitLab access",
        "constraints": ["accepts all options and constraints of the command named by --target-command"],
        "options": [
            {"name": "--target-command", "type": "string", "required": True, "help": "Subcommand name to validate"},
        ],
    },
    {
        "name": "status",
        "kind": "local",
        "supports_plan": False,
        "summary": "Inspect compact local operation state for --op-id without resubmitting",
        "options": [
            {"name": "--op-id", "type": "string", "required": True, "help": "Operation ID to inspect"},
        ],
    },
    {
        "name": "resume",
        "kind": "reconcile",
        "supports_plan": False,
        "summary": "Reconcile an interrupted or timed-out --op-id without duplicate writes",
        "options": [
            {"name": "--op-id", "type": "string", "required": True, "help": "Operation ID to reconcile"},
            {"name": "--reconcile-file", "type": "string", "help": "Internal JSON path with operation snapshot for readback"},
            {"name": "--reconcile-b64", "type": "string", "help": "Internal base64url JSON operation snapshot for readback"},
        ],
    },
    {
        "name": "workflows",
        "kind": "local",
        "supports_plan": False,
        "summary": "Show end-to-end agent workflow examples for MR review, triage, CI, and bridge resume",
        "options": [],
    },
    {
        "name": "eval",
        "kind": "local",
        "supports_plan": False,
        "summary": "Run standalone on-demand agent eval scenarios offline (not run in CI)",
        "options": [
            {"name": "--baseline", "type": "string", "help": "Baseline metrics JSON or JSONL file for comparison"},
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
            "program": "t-gitlab",
            "invocation": INVOCATION_SPEC,
            "command": spec,
            "common_options": _common_for_command(spec),
            "exit_codes": _exit_code_table(),
        }
    return {
        "schema": SCHEMA_VERSION, "ok": True, "program": "t-gitlab", "invocation": INVOCATION_SPEC,
        "description": "Agent-first GitLab MR & CI CLI executing GitLab calls on Lenovo via dp glab over the signed LAN bridge.",
        "push_branch_without_mr": {"command": BRANCH_PUSH_COMMAND, "guide": "docs/dell-lan-branch.md"},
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
        "  4. Writes verify actual GitLab state via readback before returning ok=true.",
        "  5. On exit 3 or 5 (timeout/unknown), NEVER resubmit; inspect `status --op-id <id>` and run `resume --op-id <id>`.",
        "  6. Inline comments reuse `inline_positions` (--position/--position-file UTF-8) or added/context path/line.",
        "  7. Large outputs (`diff`, `discussions`, `job-log`, `overview` failed-job overflow) return chunk handles (`read-chunk`).",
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
