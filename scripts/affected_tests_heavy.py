"""Heavy check metadata for the affected-test selector."""

from __future__ import annotations

_JIRA_LAUNCHER = "scripts/t-jira.mjs"

HEAVY_CHECKS: list[dict[str, str]] = [
    {
        "id": "token-guard",
        "tier": "heavy",
        "command": "node scripts/check-file-tokens.mjs",
        "uncovered_risk": "Fast unit tests do not measure file byte/token size and cannot catch files exceeding the 5,500-token pre-commit ceiling.",
    },
    {
        "id": "lint-staged",
        "tier": "heavy",
        "command": "npx lint-staged",
        "uncovered_risk": "Fast unit tests do not verify formatting or prettier rules enforced by the Husky pre-commit hook.",
    },
    {
        "id": "evals",
        "tier": "heavy",
        "command": "python scripts/t-gitlab.py eval",
        "uncovered_risk": "Isolated unit fixtures test component contracts, whereas standalone evals score end-to-end multi-step agent CLI journeys and detect baseline pass-rate regressions.",
    },
    {
        "id": "live-lenovo",
        "tier": "manual-live",
        "command": "manager-owned live acceptance via Lenovo signed queue + test GitLab MR",
        "uncovered_risk": "Offline API doubles cannot verify live corporate GitLab server behavior, permission boundaries, or real Lenovo dp glab + SMB queue transport.",
    },
]

_EVALS_PREFIXES = ("scripts/t_gitlab/", "tests/t_gitlab/")
# Launcher and eager imports, including implicit package initializers.
GITLAB_STARTUP_FILES = {
    "scripts/t-gitlab.py",
    "scripts/dell_lan/mr_commit_prepare.py",
    "scripts/dell_lan/shell_command.py",
    "scripts/lan_bridge/bridge_errors.py",
    "scripts/lan_bridge/file_queue.py",
    "scripts/lan_bridge/job_claim.py",
    "scripts/lan_bridge/job_payload.py",
    "scripts/lan_bridge/lan_bridge.py",
    "scripts/lan_bridge/syntax.py",
    "scripts/lan_bridge/wait.py",
    "scripts/pipeline_observer/__init__.py",
    "scripts/pipeline_observer/gate.py",
    "scripts/pipeline_observer/gate_profile.py",
    "scripts/pipeline_observer/probe.py",
    "scripts/t_gitlab/__init__.py",
    "scripts/t_gitlab/apply_commit.py",
    "scripts/t_gitlab/apply_source_import.py",
    "scripts/t_gitlab/attempt_summary.py",
    "scripts/t_gitlab/auto_lock.py",
    "scripts/t_gitlab/auto_merge_cli.py",
    "scripts/t_gitlab/auto_merge_spec.py",
    "scripts/t_gitlab/auto_reconcile.py",
    "scripts/t_gitlab/bridge_finalize.py",
    "scripts/t_gitlab/bridge_readback.py",
    "scripts/t_gitlab/bridge_reconcile.py",
    "scripts/t_gitlab/bridge_route.py",
    "scripts/t_gitlab/bridge_runner.py",
    "scripts/t_gitlab/bridge_stage.py",
    "scripts/t_gitlab/chunks.py",
    "scripts/t_gitlab/ci_retry.py",
    "scripts/t_gitlab/cli.py",
    "scripts/t_gitlab/cli_exec.py",
    "scripts/t_gitlab/cli_parser.py",
    "scripts/t_gitlab/cli_resume.py",
    "scripts/t_gitlab/common_spec.py",
    "scripts/t_gitlab/core_approval.py",
    "scripts/t_gitlab/core_ci.py",
    "scripts/t_gitlab/core_ci_wait.py",
    "scripts/t_gitlab/core_gate.py",
    "scripts/t_gitlab/core_merge.py",
    "scripts/t_gitlab/core_mr.py",
    "scripts/t_gitlab/core_mr_update.py",
    "scripts/t_gitlab/core_read.py",
    "scripts/t_gitlab/core_rebase.py",
    "scripts/t_gitlab/core_reconcile.py",
    "scripts/t_gitlab/core_source_identity.py",
    "scripts/t_gitlab/core_summary.py",
    "scripts/t_gitlab/core_write.py",
    "scripts/t_gitlab/devplatform.py",
    "scripts/t_gitlab/diff_parser.py",
    "scripts/t_gitlab/discussion_selection.py",
    "scripts/t_gitlab/discussion_validate.py",
    "scripts/t_gitlab/eval_approval.py",
    "scripts/t_gitlab/eval_auto_merge.py",
    "scripts/t_gitlab/eval_reply.py",
    "scripts/t_gitlab/evals.py",
    "scripts/t_gitlab/gitlab_client.py",
    "scripts/t_gitlab/logging_jsonl.py",
    "scripts/t_gitlab/models.py",
    "scripts/t_gitlab/overview_readiness.py",
    "scripts/t_gitlab/reconcile_result.py",
    "scripts/t_gitlab/remediation_spec.py",
    "scripts/t_gitlab/render_help.py",
    "scripts/t_gitlab/routing_spec.py",
    "scripts/t_gitlab/search_cli.py",
    "scripts/t_gitlab/spec.py",
    "scripts/t_gitlab/state.py",
    "scripts/t_gitlab/status_metrics.py",
    "scripts/t_gitlab/status_monitor.py",
    "scripts/t_gitlab/transfer_review_spec.py",
    "scripts/t_gitlab/validate.py",
    "scripts/t_gitlab/validate_result.py",
    "scripts/t_gitlab/workflows.py",
    "scripts/t_gitlab/write_baseline.py",
    "scripts/t_lan/__init__.py",
    "scripts/t_lan/queue_metrics_view.py",
}


# One eager dotted import per package. bridge_stage puts lan_bridge/
# directly on sys.path, so its bare modules bypass package initialization.
_EAGER_PACKAGE_IMPORTS = (
    "t_gitlab.cli",
    "dell_lan.mr_commit_prepare",
    "pipeline_observer.gate",
    "t_lan.queue_metrics_view",
)
# Include namespace transitions even when the initializer is a virtual
# deletion. Keep the observed inventory above exact for the startup probe.
GITLAB_STARTUP_INPUTS = GITLAB_STARTUP_FILES | {
    "scripts/" + "/".join(parts[:depth]) + "/__init__.py"
    for parts in (module.split(".") for module in _EAGER_PACKAGE_IMPORTS)
    for depth in range(1, len(parts))
}


def heavy_check_applies(
    check: dict[str, str],
    normalized_changed: list[str],
    select_all: bool = False,
) -> bool:
    """Return True when a heavy check is relevant to the changed files."""
    if check.get("tier") != "heavy":
        return False
    if select_all:
        return True
    check_id = check.get("id")
    if check_id == "evals":
        return any(
            p.startswith(_EVALS_PREFIXES) or p in GITLAB_STARTUP_INPUTS
            for p in normalized_changed
        )
    if check_id in ("token-guard", "lint-staged"):
        return bool(normalized_changed)
    return True
