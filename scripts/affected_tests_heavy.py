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
_TOKEN_GUARD_PREFIXES = ("scripts/", "skills/", "tests/", ".husky/")
_LINT_STAGED_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".py", ".json", ".ps1")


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
            p.startswith(_EVALS_PREFIXES) or p == "scripts/t-gitlab.py"
            for p in normalized_changed
        )
    if check_id == "token-guard":
        return any(
            p.startswith(_TOKEN_GUARD_PREFIXES) or p == "package.json"
            for p in normalized_changed
        )
    if check_id == "lint-staged":
        return any(
            p.endswith(_LINT_STAGED_SUFFIXES) or p.startswith(".husky/")
            for p in normalized_changed
        )
    return True
