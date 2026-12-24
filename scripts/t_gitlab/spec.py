"""Single source of truth for CLI specification, derived help (human + JSON), and workflows."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .common_spec import BRIDGE_TARGET_CONTRACT, COMMON_OPTIONS  # noqa: F401
from .workflows import BRANCH_PUSH_COMMAND, INVOCATION_SPEC, render_workflows

MAX_COMMANDS_THRESHOLD = 34

from .auto_merge_spec import AUTO_MERGE_ACTIONS, AUTO_MERGE_SPEC  # noqa: F401
from .remediation_spec import REMEDIATION_SPECS, RESOLVE_GUARDS, RETRY_GUARDS
from .transfer_review_spec import TRANSFER_REVIEW_SPEC  # noqa: F401

COMMAND_SPECS: list[dict[str, Any]] = [
    *REMEDIATION_SPECS,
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
        "summary": "Prove the open MR source project, branch and head; optional paired ref evidence",
        "options": [{"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
                    {"name": "--pair-state", "type": "boolean", "help": "Exact open/merged MR and branch snapshot with metadata digests"}],
    },
    {
        "name": "overview",
        "kind": "read",
        "supports_plan": True,
        "summary": "Compact MR summary, approvals, current-SHA pipeline, diagnostics, and bounded failed job IDs",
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
        "summary": "Read resolvable MR discussion threads by default (opt-in non-resolvable/system notes)",
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--discussion-id", "type": "string", "help": "Target discussion ID"},
            {"name": "--note-id", "type": "string", "help": "Target note ID"},
            {"name": "--unresolved", "type": "boolean", "help": "Only unresolved discussions (full threads kept)"},
            {"name": "--include-system", "type": "boolean", "help": "Include GitLab system activity notes"},
            {"name": "--include-non-resolvable", "type": "boolean", "help": "Include discussions with no resolvable notes (e.g. bot comments)"},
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
            *RESOLVE_GUARDS,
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
    TRANSFER_REVIEW_SPEC,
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
        "name": "update-mr",
        "kind": "write",
        "supports_plan": True,
        "summary": "Update an existing MR title and/or description with readback verification and diagnostics",
        "constraints": ["at_least_one_of: --title | --title-file | --description-file", "mutually_exclusive: --title | --title-file"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--title", "type": "string", "help": "New MR title"},
            {"name": "--title-file", "type": "string", "help": "UTF-8 file containing new MR title"},
            {"name": "--description-file", "type": "string", "help": "UTF-8 file containing new MR description (empty allowed)"},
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
        "name": "job-artifacts",
        "kind": "read",
        "supports_plan": True,
        "summary": "Export verified Playwright snapshot PNGs and manifest outside checkout",
        "constraints": ["MR URL, exact SHA and job ID required; Dell needs shared directories; no baseline writes"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Exact MR head SHA"},
            {"name": "--job-id", "type": "integer", "required": True, "help": "GitLab job ID"},
        ],
    },
    {
        "name": "job-log",
        "kind": "read",
        "supports_plan": True,
        "summary": "Fetch raw job trace with current-MR SHA pin (--url) or historical project scope, ANSI stripping, secret redaction, and chunks",
        "constraints": ["--url pins the MR head. With --host and --project, --attempt-summary requires --expected-sha."],
        "options": [
            {"name": "--job-id", "type": "integer", "required": True, "help": "Numeric CI job ID"},
            {"name": "--url", "type": "string", "help": "MR URL (always pins job commit against current MR head SHA)"},
            {"name": "--host", "type": "string", "help": "GitLab host (historical/project-only mode when --url omitted)"},
            {"name": "--project", "type": "string", "help": "GitLab project path (historical/project-only mode when --url omitted)"},
            {"name": "--expected-sha", "type": "string", "help": "Explicit 40-hex SHA to require (must also match MR head when --url passed)"},
            {"name": "--attempt-summary", "type": "boolean", "help": "Playwright attempts; --project requires --expected-sha."},
        ],
    },
    {
        "name": "job-retry",
        "kind": "write",
        "supports_plan": True,
        "summary": "Retry a failed CI job (MR/SHA-pinned when --url passed) and confirm new attempt",
        "constraints": ["scope: --url (pins exact MR, current SHA, and pipeline) OR (--host + --project)"],
        "options": [
            *RETRY_GUARDS,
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
        "name": "mr-summary",
        "kind": "read",
        "supports_plan": True,
        "summary": "Summarize a caller-supplied MR list with independent per-MR outcomes and optional strict profile gate",
        "constraints": [
            "repeat --url once per MR (1..50); an unavailable MR never erases the other results",
            "--profile-file applies the pipeline-observer-checks/1 gate at each MR's observed head",
        ],
        "options": [
            {"name": "--url", "type": "string", "required": True, "repeatable": True, "help": "Full GitLab MR URL (repeat for each MR)"},
            {"name": "--max-mrs", "type": "integer", "help": "Maximum selectors to summarize (1-50; default 20)"},
            {"name": "--profile-file", "type": "string", "help": "Optional required-check profile JSON (pipeline-observer-checks/1)"},
            {"name": "--profile-sha256", "type": "string", "help": "Verify exact profile bytes; set automatically by the Dell bridge"},
        ],
    },
    {
        "name": "ci-wait",
        "kind": "read",
        "supports_plan": True,
        "summary": "Bounded wait for the pipeline of one exact supplied head SHA (absence, pending, failed, unknown, drift)",
        "constraints": ["max-polls is 1-60 and interval-seconds is 0-60; terminal verdict or head drift stops polling"],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Exact pushed 40-hex head SHA"},
            {"name": "--max-polls", "type": "integer", "help": "Maximum observations (1-60; default 1)"},
            {"name": "--interval-seconds", "type": "integer", "help": "Seconds between observations (0-60; default 10)"},
        ],
    },
    {
        "name": "merge-mr",
        "kind": "write",
        "supports_plan": True,
        "summary": "Explicit merge pinned to the reviewed head SHA; GitLab decides merge policy",
        "constraints": [
            "mutually_exclusive: --squash | --no-squash (default: --squash)",
            "mutually_exclusive: --remove-source-branch | --keep-source-branch (default: keep)",
            "GitLab enforces approvals, CI, discussions and mergeability; no implicit local readiness gate",
            "explicit --pair-state-sha256 requires strict profile and fresh paired readiness on Lenovo",
        ],
        "options": [
            {"name": "--url", "type": "string", "required": True, "help": "Full GitLab MR URL"},
            {"name": "--expected-sha", "type": "string", "required": True, "help": "Reviewed 40-hex MR head SHA"},
            {"name": "--squash", "type": "boolean", "help": "Squash commits on merge (default)"},
            {"name": "--no-squash", "type": "boolean", "help": "Preserve commits on merge"},
            {"name": "--remove-source-branch", "type": "boolean", "help": "Delete the source branch after merge"},
            {"name": "--keep-source-branch", "type": "boolean", "help": "Keep the source branch (default)"},
            {"name": "--pair-state-sha256", "type": "string", "help": "Explicit paired merge: SHA256 of exact source-identity --pair-state snapshot; requires profile"},
            {"name": "--profile-file", "type": "string", "help": "Explicit opt-in CI gate (pipeline-observer-checks/1); omit for a normal merge"},
            {"name": "--profile-sha256", "type": "string", "help": "Verify exact profile bytes; set automatically by the Dell bridge"},
        ],
    },
    AUTO_MERGE_SPEC,
    {
        "name": "search",
        "kind": "local",
        "supports_plan": False,
        "summary": "Search CLI commands offline by natural-language intent (English or Russian)",
        "constraints": ["runs offline without authentication, bridge config, or queue access; --limit is 1-50 (default 5)"],
        "options": [
            {"name": "--query", "type": "string", "required": True, "help": "Natural-language command intent or command name"},
            {"name": "--limit", "type": "integer", "help": "Maximum matches to return (1-50; default 5)"},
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
    {
        "name": "routing",
        "kind": "local",
        "supports_plan": False,
        "summary": "Manage temporary routing guard exceptions (disable, enable, status)",
        "options": [
            {"name": "--service", "type": "string", "help": "Service name: gitlab or jira"},
            {"name": "--command", "type": "string", "help": "Exact raw command string"},
            {"name": "--minutes", "type": "integer", "help": "Exception duration in minutes (default: 10, max: 1440)"},
            {"name": "--user-authorized", "type": "boolean", "help": "Confirms direct user request for disable"},
        ],
    },
]

assert len(COMMAND_SPECS) <= MAX_COMMANDS_THRESHOLD


def get_command_spec(name: str) -> dict[str, Any] | None:
    for item in COMMAND_SPECS:
        if item["name"] == name:
            return item
    return None

from .render_help import render_human_help, render_json_help  # noqa: E402,F401
