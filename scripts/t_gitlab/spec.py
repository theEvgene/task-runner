"""Single source of truth for CLI specification, derived help (human + JSON), and workflows."""

from __future__ import annotations

import json
from typing import Any

from . import SCHEMA_VERSION

MAX_COMMANDS_THRESHOLD = 20

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--mode", "type": "string", "choices": ["auto", "bridge", "lenovo-local"], "default": "auto", "help": "Execution host mode"},
    {"name": "--op-id", "type": "string", "help": "Operation ID for idempotent resume and reconciliation"},
    {"name": "--plan", "type": "boolean", "help": "Optional dry-run plan without performing GitLab writes"},
    {"name": "--dry-run", "type": "boolean", "help": "Alias for --plan"},
    {"name": "--queue", "type": "string", "help": "Signed LAN bridge queue directory"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path outside queue and repo"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"], "default": None, "help": "Key encoding (defaults to raw or config)"},
    {"name": "--lenovo-python", "type": "string", "help": "Absolute Python path on Lenovo"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Absolute task-runner checkout on Lenovo"},
    {"name": "--shared-dell-dir", "type": "string", "help": "Dell SMB share path for staging/chunks"},
    {"name": "--shared-lenovo-dir", "type": "string", "help": "Lenovo SMB share path matching --shared-dell-dir"},
    {"name": "--chunk-dir", "type": "string", "help": "Chunk directory override"},
    {"name": "--state-dir", "type": "string", "help": "State journal directory override"},
    {"name": "--log-file", "type": "string", "help": "JSONL log path override"},
    {"name": "--config", "type": "string", "help": "Path to lan-bridge.json config"},
    {"name": "--wait", "type": "float", "help": "Bridge fetch wait timeout (seconds)"},
    {"name": "--poll", "type": "float", "help": "Bridge poll interval (seconds)"},
    {"name": "--job-timeout", "type": "integer", "help": "Remote worker execution timeout (1..600s)"},
]

COMMAND_SPECS: list[dict[str, Any]] = [
    {
        "name": "overview",
        "kind": "read",
        "summary": "Compact MR summary, approvals, current-SHA pipeline, and failed job IDs",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "diff",
        "kind": "read",
        "summary": "Fetch full paginated MR diff with server-limit checks and chunk handle",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "discussions",
        "kind": "read",
        "summary": "Read all or unresolved MR discussion threads (humans + bots, optional system notes)",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--unresolved", "type": "boolean", "help": "Only unresolved discussions (full threads kept)"},
            {"name": "--include-system", "type": "boolean", "help": "Include GitLab system activity notes"},
        ],
    },
    {
        "name": "reply",
        "kind": "write",
        "summary": "Reply from active account into any author's open discussion with readback check",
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
        "summary": "Resolve or unresolve a discussion thread with readback confirmation",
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
        "summary": "Publish inline review comment on existing added/context line via ready position or path/line",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--position", "type": "string", "help": "Ready-made inline position JSON emitted by diff chunks"},
            {"name": "--position-file", "type": "string", "help": "UTF-8 JSON file containing ready-made inline position"},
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
        "summary": "Create Draft/Ready MR checking expected SHA, squash, remove-source-branch, or report existing diff",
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
        "summary": "Toggle an existing MR between Draft and Ready with readback verification",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--draft", "type": "boolean", "help": "Convert MR to Draft"},
            {"name": "--ready", "type": "boolean", "help": "Mark MR Ready (non-draft)"},
        ],
    },
    {
        "name": "close-mr",
        "kind": "write",
        "summary": "Close an open MR immediately (no second confirmation) and verify state",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
        ],
    },
    {
        "name": "append-image",
        "kind": "write",
        "summary": "Upload image from calling host and append markdown link to end of actual MR description",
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
        "summary": "Rebase MR onto latest commit on its existing target branch with ancestry and head verification",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "help": "Optional expected 40-hex MR head SHA before rebasing"},
        ],
    },
    {
        "name": "approve",
        "kind": "write",
        "summary": "Approve MR checking active account identity and reviewed --expected-sha",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Reviewed 40-hex MR head SHA"},
        ],
    },
    {
        "name": "job-log",
        "kind": "read",
        "summary": "Fetch raw job trace separately with SHA verification, ANSI stripping, secret redaction, and chunks",
        "options": [
            {"name": "--job-id", "type": "integer", "required": True, "help": "Numeric CI job ID"},
            {"name": "--url", "type": "string", "help": "MR URL (binds expected SHA to current MR head)"},
            {"name": "--host", "type": "string", "help": "GitLab host (when --url is omitted)"},
            {"name": "--project", "type": "string", "help": "GitLab project path (when --url is omitted)"},
            {"name": "--expected-sha", "type": "string", "help": "Optional explicit 40-hex SHA to verify against job commit"},
        ],
    },
    {
        "name": "job-retry",
        "kind": "write",
        "summary": "Retry a failed CI job (MR/SHA-pinned when --url passed) and confirm new attempt",
        "options": [
            {"name": "--job-id", "type": "integer", "required": True, "help": "Numeric CI job ID to retry"},
            {"name": "--url", "type": "string", "help": "MR URL pinning exact MR, current SHA, and pipeline"},
            {"name": "--host", "type": "string", "help": "GitLab host (project-only mode when --url is omitted)"},
            {"name": "--project", "type": "string", "help": "GitLab project path (project-only mode when --url is omitted)"},
        ],
    },
    {
        "name": "read-chunk",
        "kind": "local",
        "summary": "Read one chunk of a previous large diff, discussions, or job-log response",
        "options": [
            {"name": "--handle", "type": "string", "required": True, "help": "Chunk handle from prior response"},
            {"name": "--chunk", "type": "integer", "required": True, "help": "1-based chunk index"},
        ],
    },
    {
        "name": "validate",
        "kind": "local",
        "summary": "Offline validation of arguments and inputs without queue or GitLab access",
        "options": [
            {"name": "--target-command", "type": "string", "help": "Subcommand name to validate"},
        ],
    },
    {
        "name": "status",
        "kind": "local",
        "summary": "Inspect local operation state for --op-id without resubmitting",
        "options": [
            {"name": "--op-id", "type": "string", "required": True, "help": "Operation ID to inspect"},
        ],
    },
    {
        "name": "resume",
        "kind": "reconcile",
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
        "summary": "Show end-to-end agent workflow examples for MR review, triage, CI, and bridge resume",
        "options": [],
    },
    {
        "name": "eval",
        "kind": "local",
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


def render_json_help(command: str | None = None) -> dict[str, Any]:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return {"schema": SCHEMA_VERSION, "error": f"Unknown command: {command}"}
        return {
            "schema": SCHEMA_VERSION,
            "program": "t-gitlab",
            "command": spec,
            "common_options": COMMON_OPTIONS,
            "exit_codes": _exit_code_table(),
        }
    return {
        "schema": SCHEMA_VERSION,
        "program": "t-gitlab",
        "description": "Agent-first GitLab MR & CI CLI executing GitLab calls on Lenovo via dp glab over the signed LAN bridge.",
        "command_count": len(COMMAND_SPECS),
        "commands": COMMAND_SPECS,
        "common_options": COMMON_OPTIONS,
        "exit_codes": _exit_code_table(),
    }


def _exit_code_table() -> dict[str, str]:
    return {
        "0": "Success (read complete or mutation verified via readback)",
        "1": "Blocked / verification mismatch (e.g., SHA drift, invalid diff line, permission 401/403)",
        "2": "Invalid CLI input, URL, or offline configuration refusal",
        "3": "Bridge transport timeout or unknown worker outcome (resume by --op-id; never resubmit)",
        "4": "GitLab state conflict (409/422)",
        "5": "Mutation outcome uncertain after write attempt (reconcile readback required before retry)",
        "6": "Incomplete pagination or GitLab server diff/limit truncation",
    }


def render_human_help(command: str | None = None) -> str:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return f"Unknown command: {command}\nRun `t-gitlab --help` to see all commands."
        lines = [
            f"t-gitlab {spec['name']} - {spec['summary']}",
            "",
            f"Kind: {spec['kind']}",
            "",
            "Options:",
        ]
        for opt in spec["options"]:
            req = " (required)" if opt.get("required") else ""
            lines.append(f"  {opt['name']:<20} {opt['type']}{req} - {opt['help']}")
        lines.extend(["", "Run `t-gitlab --help --json` for machine-readable schema."])
        return "\n".join(lines)

    lines = [
        "t-gitlab - Agent-First GitLab CLI (Dell <-> Signed LAN Bridge <-> Lenovo dp glab)",
        "",
        "AGENT WORKFLOW GUIDE:",
        "  1. Auth runs ONLY on Lenovo (`dp glab api`); never pass tokens on Dell.",
        "  2. Validate inputs offline (`t-gitlab validate ...` or `--plan`).",
        "  3. All stdout payloads are compact JSON with `next_actions` (<= 1 per kind).",
        "  4. Every write verifies actual GitLab state via readback before returning ok=true.",
        "  5. On timeout/interruption (exit 3 or 5), NEVER resubmit; run `t-gitlab resume --op-id <id>`.",
        "  6. Inline comments reuse ready `inline_positions` from `diff` chunks (--position/--position-file) or strict added/context path/line.",
        "  7. Large outputs (diff, discussions, job-log) write chunk handles; inspect with `read-chunk`.",
        "",
        "COMMANDS:",
    ]
    for spec in COMMAND_SPECS:
        lines.append(f"  {spec['name']:<16} [{spec['kind']:<9}] {spec['summary']}")
    lines.extend(
        [
            "",
            "EXIT CODES:",
            *[f"  {k}  {v}" for k, v in _exit_code_table().items()],
            "",
            "Use `t-gitlab <command> --help` or `t-gitlab --help --json` for full option schemas.",
        ]
    )
    return "\n".join(lines)


def render_workflows() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "workflows",
        "workflows": [
            {
                "name": "Triage and reply to unresolved MR discussions",
                "steps": [
                    "t-gitlab discussions --url <MR_URL> --unresolved",
                    "t-gitlab reply --url <MR_URL> --discussion-id <ID> --body <TEXT> --op-id <OP_ID>",
                    "t-gitlab resolve --url <MR_URL> --discussion-id <ID> --resolved",
                ],
            },
            {
                "name": "Review diff, leave strict inline comment, and approve pinned SHA",
                "steps": [
                    "t-gitlab overview --url <MR_URL>",
                    "t-gitlab diff --url <MR_URL>",
                    "t-gitlab read-chunk --handle <DIFF_HANDLE> --chunk 1",
                    "t-gitlab comment-line --url <MR_URL> --position-file <POS_JSON> --body <TEXT>",
                    "t-gitlab approve --url <MR_URL> --expected-sha <SHA>",
                ],
            },
            {
                "name": "Inspect CI failure separately and retry failed job",
                "steps": [
                    "t-gitlab overview --url <MR_URL>",
                    "t-gitlab job-log --url <MR_URL> --job-id <JOB_ID>",
                    "t-gitlab job-retry --url <MR_URL> --job-id <JOB_ID>",
                ],
            },
            {
                "name": "Rebase MR onto latest target tip and verify ancestry",
                "steps": [
                    "t-gitlab rebase --url <MR_URL> --expected-sha <SHA> --plan",
                    "t-gitlab rebase --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>",
                    "t-gitlab resume --op-id <OP_ID>",
                ],
            },
            {
                "name": "Recover interrupted operation safely",
                "steps": [
                    "t-gitlab status --op-id <OP_ID>",
                    "t-gitlab resume --op-id <OP_ID>",
                ],
            },
        ],
    }
