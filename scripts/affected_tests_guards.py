"""Declarative command-guard tables for affected-test dispatch."""

from __future__ import annotations

# Verified lazy dispatcher:dependency stems under scripts/t_gitlab, reachable
# only for transfer-review. bridge_stage stages input_file only for it.
# Unlisted dynamic or unconditional edges keep ordinary broad traversal.
_DISPATCH_GUARDS = (
    "bridge_runner:transfer_review_evidence",
    "bridge_stage:transfer_review_evidence",
    "cli:transfer_review_evidence",
    "cli_exec:transfer_review_exec",
    "core_reconcile:transfer_review_reconcile",
    "validate:transfer_review_evidence",
    "validate:transfer_review_input",
)
GITLAB_COMMAND_DISPATCH: dict[tuple[str, str], str] = {
    (f"scripts/t_gitlab/{dispatcher}.py", f"scripts/t_gitlab/{dependency}.py"): "transfer-review"
    for entry in _DISPATCH_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}

# Status-only module wiring. queue_metrics_view loads queue_metrics only on
# status metric calls, so only status invocations consume its bytes;
# unconditional imports keep the ordinary broad traversal via the guard check.
_STATUS_DISPATCH_GUARDS = (
    "t_lan/queue_metrics_view:lan_bridge/queue_metrics",
)
STATUS_COMMAND_DISPATCH: dict[tuple[str, str], str] = {
    (f"scripts/{dispatcher}.py", f"scripts/{dependency}.py"): "status"
    for entry in _STATUS_DISPATCH_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}
ROUTING_COMMAND_DISPATCH: dict[tuple[str, str], str] = {
    ("scripts/t_lan/cli.py", "scripts/routing_guard.py"): "routing",
    ("scripts/t_gitlab/cli.py", "scripts/routing_guard.py"): "routing",
    ("scripts/t-jira.mjs", "scripts/routing_guard.py"): "routing",
}
COMMAND_DISPATCH: dict[tuple[str, str], str | tuple[str, ...]] = {
    **GITLAB_COMMAND_DISPATCH,
    **STATUS_COMMAND_DISPATCH,
    **ROUTING_COMMAND_DISPATCH,
}

# These imports are unconditional, but only the listed commands use them.
_UNCONDITIONAL_COMMAND_GUARDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cli:evals", ("eval",)),
    ("core_ci:devplatform", ("overview", "mr-summary")),
    ("core_gate:devplatform", (
        "pipeline-verify", "mr-summary", "merge-mr", "remediation-overview", "remediate-mr",
    )),
    ("core_merge:devplatform", ("merge-mr", "remediation-overview", "remediate-mr")),
    ("core_write:core_approval", ("approve",)),
    ("core_reconcile:core_approval", ("approve",)),
    ("cli_exec:cli_resume", ("resume",)),
    ("cli_exec:auto_merge_cli", ("auto-merge",)),
    ("validate:auto_merge_cli", ("auto-merge",)),
    ("cli_resume:auto_reconcile", ("auto-merge",)),
    ("spec:auto_merge_spec", ("auto-merge", "search", "--help", "surface:spec")),
    ("search_cli:intent_search", ("search",)),
    ("spec:workflows", ("workflows",)),
    ("render_help:workflows", ("workflows",)),
    ("cli_exec:auto_lock", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "transfer-review", "update-mr",
    )),
    ("cli_exec:core_mr", (
        "create-mr", "set-draft", "close-mr", "append-image", "rebase", "update-mr",
    )),
    ("cli_resume:core_mr", (
        "create-mr", "set-draft", "close-mr", "append-image", "rebase", "update-mr",
    )),
    ("core_ci:overview_readiness", (
        "overview", "mr-summary", "pipeline-verify", "remediation-overview",
        "remediate-mr", "merge-mr", "update-mr",
    )),
    ("core_merge:overview_readiness", (
        "merge-mr", "remediation-overview", "remediate-mr",
    )),
    ("cli_exec:core_write", ("reply", "resolve", "comment-line", "approve")),
    ("cli_resume:core_write", ("reply", "resolve", "comment-line", "approve")),
    ("cli_exec:core_reconcile", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "create-mr", "job-retry", "remediate-mr",
        "transfer-review", "update-mr",
    )),
    ("cli_resume:core_reconcile", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "create-mr", "job-retry", "remediate-mr",
        "transfer-review", "update-mr",
    )),
)
COMMAND_SCOPED_DISPATCH: dict[tuple[str, str], tuple[str, ...]] = {
    (f"scripts/t_gitlab/{dispatcher}.py", f"scripts/t_gitlab/{dependency}.py"): commands
    for entry, commands in _UNCONDITIONAL_COMMAND_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}

# Commands whose words are too common as data literals; require an actual
# argv/CLI invocation (or an explicit operation record command) instead of any
# standalone string constant.
_CONTEXTUAL_COMMANDS = frozenset({"status", "eval", "resume", "approve"})
# Non-command API surfaces that consume a spec entry. Tests using these symbols
# are selected even when they do not invoke the guarded command itself.
_SURFACE_SYMBOLS: dict[str, frozenset[str]] = {
    "surface:spec": frozenset({
        "COMMAND_SPECS", "COMMON_OPTIONS", "MAX_COMMANDS_THRESHOLD", "get_command_spec",
        "AUTO_MERGE_SPEC", "AUTO_MERGE_ACTIONS", "render_json_help", "render_human_help",
    }),
}
