"""Mandatory fail-closed checks for the t-git mirror-pr workflow.

Every check is pure and raises a typed ``TGitError`` on refusal. The
orchestrator and the local Git planner share these functions so the same
invariants hold for remote observations and local rewrites.
"""

from __future__ import annotations

import re
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_UNKNOWN, TGitError

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_READY_VERDICTS = {"exact", "tree-equivalent", "patch-equivalent"}
_CLEAN_PIPELINE_STATES = {"success", "none"}


def _sha(value: Any, field: str, *, exit_code: int = EXIT_UNKNOWN) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise TGitError(
            "mirror-pr-sha-invalid",
            f"{field} requires an exact 40-hex commit SHA",
            exit_code=exit_code,
            details={"field": field},
        )
    return value


def _optional_sha(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _sha(value, field)


def _paths(value: Any, field: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or any(not isinstance(p, str) for p in value):
        raise TGitError(
            "mirror-pr-change-set-invalid",
            f"{field} must be a list of file paths",
            exit_code=EXIT_UNKNOWN,
            details={"field": field},
        )
    return sorted(set(value))


def _change_set(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TGitError(
            "mirror-pr-change-set-invalid",
            f"{field} must be a change-set object",
            exit_code=EXIT_UNKNOWN,
            details={"field": field},
        )
    paths = _paths(value.get("paths", []), f"{field}.paths")
    digest = value.get("digest")
    if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
        raise TGitError(
            "mirror-pr-change-set-invalid",
            f"{field}.digest must be a 64-hex SHA-256 or null",
            exit_code=EXIT_UNKNOWN,
            details={"field": f"{field}.digest"},
        )
    if paths and digest is None:
        raise TGitError(
            "mirror-pr-change-set-invalid",
            f"{field}.digest is required when the change set has paths",
            exit_code=EXIT_UNKNOWN,
            details={"field": f"{field}.digest"},
        )
    return {**value, "paths": paths, "digest": digest}


def verify_base_freshness(
    *,
    phase: str,
    gitlab_master_sha: str,
    github_master_sha: str,
    expected_master_sha: str | None = None,
    feature_base_sha: str | None = None,
    branch: str = "master",
) -> dict[str, Any]:
    """Prove the canonical base: GitLab remote master -> GitHub mirror master.

    The remote GitLab base is authoritative. The GitHub mirror base must match
    it, and any feature branch already prepared for this operation must be
    based on that exact mirrored master. Any mismatch refuses before a feature
    branch or MR write.
    """

    gitlab = _sha(gitlab_master_sha, "gitlab_master_sha")
    github = _sha(github_master_sha, "github_master_sha")
    expected = _optional_sha(expected_master_sha, "expected_master_sha")
    feature_base = _optional_sha(feature_base_sha, "feature_base_sha")

    def stale(reason: str, **details: Any) -> None:
        raise TGitError(
            "mirror-pr-stale-base",
            "The canonical base moved or the GitHub mirror base is stale; "
            "diagnose base freshness and prepare a new operation before publishing",
            exit_code=EXIT_CONFLICT,
            hint="Refresh/sync the GitHub mirror master from GitLab remote master, "
                 "then rerun with a fresh --op-id.",
            details={
                "reason": reason,
                "phase": phase,
                "branch": branch,
                "gitlab_master_sha": gitlab,
                "github_master_sha": github,
                "expected_master_sha": expected,
                "feature_base_sha": feature_base,
                **details,
            },
        )

    if expected is not None and gitlab != expected:
        stale("gitlab-remote-master-moved", expected_master_sha=expected,
              observed_master_sha=gitlab)
    if github != gitlab:
        stale("github-mirror-master-mismatch")
    if feature_base is not None and feature_base != github:
        stale("feature-base-stale")
    return {
        "ok": True,
        "phase": phase,
        "branch": branch,
        "gitlab_master_sha": gitlab,
        "github_master_sha": github,
        "expected_master_sha": expected,
        "feature_base_sha": feature_base,
    }


def check_sha_not_drifted(
    *,
    ref: str,
    phase: str,
    expected: str | None,
    observed: str | None,
    allow_absent: bool = False,
) -> dict[str, Any]:
    """Re-read exact branch SHA immediately before a write; fail closed."""

    exp = _optional_sha(expected, "expected")
    obs = _optional_sha(observed, "observed")
    if exp is None and not allow_absent:
        raise TGitError(
            "mirror-pr-sha-drift",
            "An exact expected branch SHA is required before a write",
            exit_code=EXIT_CONFLICT,
            details={"ref": ref, "phase": phase, "expected": exp, "observed": obs},
        )
    if obs != exp:
        raise TGitError(
            "mirror-pr-sha-drift",
            "The branch SHA drifted before the write; no mutation was sent",
            exit_code=EXIT_CONFLICT,
            hint="Re-read the branch and restart with a fresh --op-id after diagnosis.",
            details={"ref": ref, "phase": phase, "expected": exp, "observed": obs},
        )
    return {"ok": True, "ref": ref, "phase": phase, "expected": exp, "observed": obs}


def check_extraneous_changes(
    *,
    expected_paths: list[str],
    observed_paths: list[str],
    expected_digest: str | None = None,
    observed_digest: str | None = None,
    label: str = "feature",
) -> dict[str, Any]:
    """Detect unexpected file growth or diff changes relative to the base."""

    expected = _paths(expected_paths, "expected_paths")
    observed = _paths(observed_paths, "observed_paths")
    extra = sorted(set(observed) - set(expected))
    missing = sorted(set(expected) - set(observed))
    if extra:
        raise TGitError(
            "mirror-pr-extraneous-change",
            f"{label} contains unexpected changed files; diagnose base and history first",
            exit_code=EXIT_CONFLICT,
            hint="Inspect the rewritten history relative to its base; do not publish "
                 "or mark the MR Ready until the change set matches.",
            details={"label": label, "extra_paths": extra, "expected_paths": expected,
                     "observed_paths": observed},
        )
    if missing:
        raise TGitError(
            "mirror-pr-change-set-mismatch",
            f"{label} is missing expected changed files",
            exit_code=EXIT_CONFLICT,
            details={"label": label, "missing_paths": missing,
                     "expected_paths": expected, "observed_paths": observed},
        )
    if expected_digest is not None and observed_digest is not None \
            and expected_digest != observed_digest:
        raise TGitError(
            "mirror-pr-change-set-mismatch",
            f"{label} changed content differs from the expected diff",
            exit_code=EXIT_CONFLICT,
            hint="Diagnose base freshness and branch history before publishing.",
            details={"label": label, "expected_digest": expected_digest,
                     "observed_digest": observed_digest},
        )
    if expected_digest is not None and observed_digest is None:
        raise TGitError(
            "mirror-pr-change-set-mismatch",
            f"{label} has no proven diff digest",
            exit_code=EXIT_CONFLICT,
            details={"label": label, "expected_digest": expected_digest,
                     "observed_digest": None},
        )
    return {"ok": True, "label": label, "paths": observed,
            "digest": observed_digest, "extra_paths": [], "missing_paths": []}


def check_change_set_composition(
    *,
    before: dict[str, Any],
    after: dict[str, Any],
    label: str = "feature-rewrite",
) -> dict[str, Any]:
    """Compare file lists and diffs relative to their respective bases."""

    old = _change_set(before, "before")
    new = _change_set(after, "after")
    evidence = check_extraneous_changes(
        expected_paths=old["paths"],
        observed_paths=new["paths"],
        expected_digest=old["digest"],
        observed_digest=new["digest"],
        label=label,
    )
    if old.get("base_sha") and new.get("base_sha") \
            and old.get("head_sha") and new.get("head_sha"):
        _optional_sha(old["base_sha"], "before.base_sha")
        _optional_sha(old["head_sha"], "before.head_sha")
        _optional_sha(new["base_sha"], "after.base_sha")
        _optional_sha(new["head_sha"], "after.head_sha")
    return {
        **evidence,
        "before": {"base_sha": old.get("base_sha"), "head_sha": old.get("head_sha"),
                   "paths": old["paths"], "digest": old["digest"]},
        "after": {"base_sha": new.get("base_sha"), "head_sha": new.get("head_sha"),
                  "paths": new["paths"], "digest": new["digest"]},
    }


def equivalence_verdict(github: dict[str, Any], gitlab: dict[str, Any]) -> dict[str, Any]:
    """Classify content equivalence; exact SHA match is the fast path."""

    if not isinstance(github, dict) or not isinstance(gitlab, dict):
        raise TGitError("mirror-pr-equivalence-unavailable",
                        "Both provider observations are required",
                        exit_code=EXIT_UNKNOWN)
    gh_head = github.get("head_sha")
    gl_head = gitlab.get("head_sha")
    if not isinstance(gh_head, str) or not _SHA.fullmatch(gh_head) \
            or not isinstance(gl_head, str) or not _SHA.fullmatch(gl_head):
        raise TGitError(
            "mirror-pr-equivalence-unavailable",
            "Both sides must prove an exact head SHA before equivalence is trusted",
            exit_code=EXIT_UNKNOWN,
            details={"github_head_sha": gh_head, "gitlab_head_sha": gl_head},
        )
    gh_base = github.get("base_sha")
    gl_base = gitlab.get("base_sha")
    base_equal = bool(gh_base and gl_base and gh_base == gl_base)
    if gh_head == gl_head:
        return {"proven": True, "verdict": "exact", "headShaEqual": True,
                "baseShaEqual": base_equal, "patchEqual": True,
                "reason": "head SHAs are identical (SHA fast path)"}
    gh_tree = github.get("tree_sha")
    gl_tree = gitlab.get("tree_sha")
    gh_base_tree = github.get("base_tree_sha")
    gl_base_tree = gitlab.get("base_tree_sha")
    base_tree_equal = bool(gh_base_tree and gl_base_tree and gh_base_tree == gl_base_tree)
    if gh_tree and gl_tree and isinstance(gh_tree, str) and isinstance(gl_tree, str) \
            and _SHA.fullmatch(gh_tree) and _SHA.fullmatch(gl_tree) \
            and gh_tree == gl_tree and (base_equal or base_tree_equal):
        return {"proven": True, "verdict": "tree-equivalent", "headShaEqual": False,
                "baseShaEqual": base_equal, "baseTreeEqual": base_tree_equal,
                "patchEqual": True, "treeEqual": True,
                "reason": "final trees and base trees are identical"}
    gh_cs = github.get("change_set")
    gl_cs = gitlab.get("change_set")
    if isinstance(gh_cs, dict) and isinstance(gl_cs, dict):
        gh_digest, gl_digest = gh_cs.get("digest"), gl_cs.get("digest")
        gh_paths = _paths(gh_cs.get("paths", []), "github.change_set.paths")
        gl_paths = _paths(gl_cs.get("paths", []), "gitlab.change_set.paths")
        if gh_digest and gl_digest and isinstance(gh_digest, str) \
                and isinstance(gl_digest, str) and _DIGEST.fullmatch(gh_digest) \
                and _DIGEST.fullmatch(gl_digest):
            equal = gh_digest == gl_digest and gh_paths == gl_paths
            if equal:
                return {"proven": True, "verdict": "patch-equivalent",
                        "headShaEqual": False, "baseShaEqual": base_equal,
                        "patchEqual": True, "patchDigest": {
                            "github": gh_digest, "gitlab": gl_digest},
                        "paths": gh_paths,
                        "reason": "normalized change sets relative to base are identical"}
            return {"proven": False, "verdict": "divergent", "headShaEqual": False,
                    "baseShaEqual": base_equal, "patchEqual": False,
                    "patchDigest": {"github": gh_digest, "gitlab": gl_digest},
                    "githubPaths": gh_paths, "gitlabPaths": gl_paths,
                    "reason": "changed file lists or diffs differ"}
    if base_equal and gh_tree and gl_tree and gh_tree != gl_tree:
        return {"proven": False, "verdict": "divergent", "headShaEqual": False,
                "baseShaEqual": True, "treeEqual": False, "patchEqual": False,
                "githubTree": gh_tree, "gitlabTree": gl_tree,
                "reason": "final trees differ on the same base"}
    return {"proven": False, "verdict": "unavailable", "headShaEqual": False,
            "baseShaEqual": base_equal,
            "reason": "no equal head, tree or normalized change-set evidence"}


def check_content_equivalence(
    github: dict[str, Any], gitlab: dict[str, Any]
) -> dict[str, Any]:
    """Fail closed unless GitHub and GitLab content are proven equivalent."""

    result = equivalence_verdict(github, gitlab)
    if result["proven"]:
        return result
    if result["verdict"] == "unavailable":
        raise TGitError(
            "mirror-pr-equivalence-unavailable",
            "Content equivalence could not be proven across providers",
            exit_code=EXIT_UNKNOWN,
            hint="Re-read both heads, trees and diffs; never mark Ready on unavailable evidence.",
            details=result,
        )
    raise TGitError(
        "mirror-pr-content-divergence",
        "GitHub and GitLab content diverged; no Ready transition is permitted",
        exit_code=EXIT_BLOCKED,
        hint="Diagnose base freshness and branch history before retrying.",
        details=result,
    )


def assess_ready(
    *,
    equivalence: dict[str, Any],
    composition_ok: bool,
    conflicts: Any = None,
    pipeline: dict[str, Any] | None = None,
    github_ci: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate --ready-if-clean preconditions without mutating anything."""

    blockers: list[str] = []
    verdict = equivalence.get("verdict") if isinstance(equivalence, dict) else None
    proven = isinstance(equivalence, dict) and equivalence.get("proven") is True \
        and verdict in _READY_VERDICTS
    if not proven:
        blockers.append("content-equivalence-unproven")
    if not composition_ok:
        blockers.append("change-set-composition-unclean")
    if conflicts:
        if isinstance(conflicts, (list, tuple, set, dict)) and not conflicts:
            pass
        else:
            blockers.append("merge-conflicts")
    gitlab_state = "none"
    if isinstance(pipeline, dict):
        gitlab_state = str(pipeline.get("state") or "unknown")
        if gitlab_state in _CLEAN_PIPELINE_STATES \
                and (pipeline.get("complete") is not True
                     or pipeline.get("pinned") is not True):
            gitlab_state = "incomplete"
    elif isinstance(pipeline, str):
        gitlab_state = pipeline
    if gitlab_state not in _CLEAN_PIPELINE_STATES:
        blockers.append(f"gitlab-pipeline-{gitlab_state}")
    if isinstance(github_ci, dict):
        gh_state = str(github_ci.get("state") or "unknown")
        if gh_state in _CLEAN_PIPELINE_STATES \
                and github_ci.get("complete") is False:
            gh_state = "incomplete"
        if gh_state not in _CLEAN_PIPELINE_STATES:
            blockers.append(f"github-checks-{gh_state}")
    return {
        "allowed": not blockers,
        "equivalence_proven": proven,
        "verdict": verdict,
        "composition_ok": composition_ok,
        "pipeline_state": gitlab_state,
        "blockers": blockers,
    }


def require_ready_transition(gate: dict[str, Any]) -> dict[str, Any]:
    """Forbid Ready / Draft removal unless equivalence was proven first."""

    if not isinstance(gate, dict) or gate.get("equivalence_proven") is not True:
        raise TGitError(
            "mirror-pr-draft-removal-forbidden",
            "Marking an MR Ready or changing Draft state requires proven content equivalence",
            exit_code=EXIT_BLOCKED,
            details=gate if isinstance(gate, dict) else {"gate": gate},
        )
    return gate
