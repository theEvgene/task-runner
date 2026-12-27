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
# Launcher and imports outside t_gitlab loaded before command dispatch.
_EVALS_STARTUP_FILES = {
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
    "scripts/t_lan/__init__.py",
    "scripts/t_lan/queue_metrics_view.py",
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
            p.startswith(_EVALS_PREFIXES) or p in _EVALS_STARTUP_FILES
            for p in normalized_changed
        )
    if check_id in ("token-guard", "lint-staged"):
        return bool(normalized_changed)
    return True
