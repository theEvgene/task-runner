"""Pure GitLab MR diagnostics from raw API payloads."""

from __future__ import annotations

from typing import Any


def _safe_target(target: str | None) -> str:
    if isinstance(target, str) and target.strip():
        return target.strip()
    return "<mr_url>"


def _action(command: str, reason: str) -> dict[str, str]:
    return {"command": command, "reason": reason}


def _mr_sha(mr: dict[str, Any]) -> str | None:
    sha = mr.get("sha")
    if isinstance(sha, str) and sha.strip():
        return sha.strip()
    diff_refs = mr.get("diff_refs")
    if isinstance(diff_refs, dict):
        head_sha = diff_refs.get("head_sha")
        if isinstance(head_sha, str) and head_sha.strip():
            return head_sha.strip()
    return None


def _diagnose_merge_and_rebase(
    mr: dict[str, Any],
    mr_url: str,
    issues: list[dict[str, Any]],
) -> None:
    merge_error = mr.get("merge_error")
    detailed_status = mr.get("detailed_merge_status")
    rebase_failed_flag = mr.get("rebase_failed") is True or detailed_status == "rebase_failed"

    if isinstance(merge_error, str) and merge_error.strip():
        err_text = merge_error.strip()
        issues.append({
            "code": "merge_error",
            "severity": "error",
            "evidence": {
                "merge_error": err_text,
                "detailed_merge_status": detailed_status,
                "has_conflicts": mr.get("has_conflicts"),
            },
            "next_actions": [
                _action(f"t-gitlab overview --target {mr_url}", "Inspect MR state and merge_error details"),
                _action(f"t-gitlab rebase --target {mr_url}", "Rebase MR onto target branch"),
            ],
        })
        if "rebase" in err_text.lower() and not rebase_failed_flag:
            rebase_failed_flag = True

    if rebase_failed_flag:
        issues.append({
            "code": "rebase_failed",
            "severity": "error",
            "evidence": {
                "rebase_failed": mr.get("rebase_failed"),
                "merge_error": merge_error,
                "detailed_merge_status": detailed_status,
            },
            "next_actions": [
                _action(f"t-gitlab rebase --target {mr_url}", "Retry rebase or resolve conflicts locally"),
            ],
        })

    if mr.get("has_conflicts") is True or detailed_status == "conflict":
        issues.append({
            "code": "conflicts",
            "severity": "error",
            "evidence": {
                "has_conflicts": mr.get("has_conflicts"),
                "detailed_merge_status": detailed_status,
            },
            "next_actions": [
                _action(f"t-gitlab overview --target {mr_url}", "Confirm conflicted MR state before local resolution"),
            ],
        })

    if detailed_status == "need_rebase":
        issues.append({
            "code": "rebase_required",
            "severity": "error",
            "evidence": {
                "detailed_merge_status": detailed_status,
                "diverged_commits_count": mr.get("diverged_commits_count"),
            },
            "next_actions": [
                _action(f"t-gitlab rebase --target {mr_url}", "Rebase MR onto target branch"),
            ],
        })

    behind_by = mr.get("behind_by")
    if not isinstance(behind_by, int) or isinstance(behind_by, bool):
        behind_by = mr.get("diverged_commits_count")
    if isinstance(behind_by, int) and not isinstance(behind_by, bool) and behind_by > 0:
        issues.append({
            "code": "behind_by",
            "severity": "warning",
            "evidence": {"behind_by": behind_by},
            "next_actions": [
                _action(f"t-gitlab rebase --target {mr_url}", f"Rebase MR ({behind_by} commits behind target)"),
            ],
        })


def _diagnose_discussions(
    discussions: list[dict[str, Any]] | None,
    mr_url: str,
    issues: list[dict[str, Any]],
    unknown: list[dict[str, str]],
) -> None:
    if discussions is None:
        unknown.append({"field": "discussions", "reason": "not_provided"})
        return
    if not isinstance(discussions, list):
        unknown.append({"field": "discussions", "reason": "invalid_type"})
        return

    unresolved_count = 0
    resolvable_count = 0
    for disc in discussions:
        if not isinstance(disc, dict):
            continue
        notes = [n for n in (disc.get("notes") or []) if isinstance(n, dict)]
        resolvable = [n for n in notes if n.get("resolvable") is True]
        if not resolvable:
            continue
        resolvable_count += 1
        if any(n.get("resolved") is False for n in resolvable):
            unresolved_count += 1

    if unresolved_count > 0:
        issues.append({
            "code": "unresolved_discussions",
            "severity": "error",
            "evidence": {
                "unresolved_count": unresolved_count,
                "resolvable_count": resolvable_count,
            },
            "next_actions": [
                _action(f"t-gitlab discussions --target {mr_url}", "List unresolved discussion threads"),
            ],
        })


def _diagnose_approvals(
    approvals: dict[str, Any] | None,
    mr_url: str,
    issues: list[dict[str, Any]],
    unknown: list[dict[str, str]],
) -> None:
    if approvals is None:
        unknown.append({"field": "approvals", "reason": "not_provided"})
        return
    if not isinstance(approvals, dict):
        unknown.append({"field": "approvals", "reason": "invalid_type"})
        return

    approvals_left = approvals.get("approvals_left")
    approvals_required = approvals.get("approvals_required")
    approved_by = approvals.get("approved_by")
    approved_count = len(approved_by) if isinstance(approved_by, list) else 0

    missing_count: int | None = None
    if isinstance(approvals_left, int) and not isinstance(approvals_left, bool):
        missing_count = max(0, approvals_left)
    elif isinstance(approvals_required, int) and not isinstance(approvals_required, bool):
        missing_count = max(0, approvals_required - approved_count)

    if missing_count is None:
        unknown.append({"field": "approvals", "reason": "missing_counts"})
        return

    if missing_count > 0:
        issues.append({
            "code": "missing_approvals",
            "severity": "error",
            "evidence": {
                "missing_count": missing_count,
                "approvals_required": approvals_required,
                "approved_count": approved_count,
            },
            "next_actions": [
                _action(f"t-gitlab overview --target {mr_url}", "Check required approval rules and reviewers"),
            ],
        })


def _diagnose_ci(
    mr: dict[str, Any],
    pipeline: dict[str, Any] | None,
    mr_url: str,
    issues: list[dict[str, Any]],
) -> None:
    effective_pipeline = pipeline if pipeline is not None else (mr.get("head_pipeline") or mr.get("pipeline"))
    mr_sha = _mr_sha(mr)

    if not isinstance(effective_pipeline, dict):
        issues.append({
            "code": "ci_missing",
            "severity": "error",
            "evidence": {"mr_sha": mr_sha, "pipeline": None},
            "next_actions": [
                _action(f"t-gitlab ci-overview --target {mr_url}", "Check CI pipeline status for MR"),
            ],
        })
        return

    pipeline_sha = effective_pipeline.get("sha")
    if isinstance(mr_sha, str) and isinstance(pipeline_sha, str) and pipeline_sha.strip() and pipeline_sha.strip() != mr_sha:
        issues.append({
            "code": "ci_stale",
            "severity": "error",
            "evidence": {
                "mr_sha": mr_sha,
                "pipeline_sha": pipeline_sha.strip(),
                "pipeline_id": effective_pipeline.get("id"),
            },
            "next_actions": [
                _action(f"t-gitlab ci-overview --target {mr_url}", "Verify pipeline SHA matches MR head"),
            ],
        })

    status = str(effective_pipeline.get("status") or "").strip().lower()
    if status in {"failed", "canceled"}:
        issues.append({
            "code": "ci_failed",
            "severity": "error",
            "evidence": {
                "status": status,
                "pipeline_id": effective_pipeline.get("id"),
                "pipeline_sha": pipeline_sha,
            },
            "next_actions": [
                _action(f"t-gitlab ci-overview --target {mr_url}", "Inspect failed CI jobs"),
            ],
        })
    elif status in {"running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"}:
        issues.append({
            "code": "ci_running",
            "severity": "warning",
            "evidence": {
                "status": status,
                "pipeline_id": effective_pipeline.get("id"),
                "pipeline_sha": pipeline_sha,
            },
            "next_actions": [
                _action(f"t-gitlab ci-overview --target {mr_url}", "Wait for running CI pipeline to complete"),
            ],
        })


def _diagnose_external_checks(
    checks: list[dict[str, Any]] | None,
    mr_url: str,
    issues: list[dict[str, Any]],
    unknown: list[dict[str, str]],
) -> None:
    if checks is None:
        unknown.append({"field": "checks", "reason": "not_provided"})
        return
    if not isinstance(checks, list):
        unknown.append({"field": "checks", "reason": "invalid_type"})
        return

    failed_names: list[str] = []
    pending_names: list[str] = []
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        name = str(chk.get("name") or chk.get("id") or "unknown")
        status = str(chk.get("status") or "").strip().lower()
        if status == "failed":
            failed_names.append(name)
        elif status in {"pending", "running"}:
            pending_names.append(name)

    if failed_names:
        issues.append({
            "code": "external_check_failed",
            "severity": "error",
            "evidence": {"failed_checks": failed_names, "count": len(failed_names)},
            "next_actions": [
                _action(f"t-gitlab overview --target {mr_url}", "Inspect failed external status checks"),
            ],
        })

    if pending_names:
        issues.append({
            "code": "external_check_pending",
            "severity": "warning",
            "evidence": {"pending_checks": pending_names, "count": len(pending_names)},
            "next_actions": [
                _action(f"t-gitlab overview --target {mr_url}", "Wait for pending external status checks"),
            ],
        })


def diagnose(
    mr: dict[str, Any],
    *,
    approvals: dict[str, Any] | None = None,
    discussions: list[dict[str, Any]] | None = None,
    checks: list[dict[str, Any]] | None = None,
    pipeline: dict[str, Any] | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Diagnose all concurrent blockers and unknowns for a GitLab MR."""
    issues: list[dict[str, Any]] = []
    unknown: list[dict[str, str]] = []
    mr_url = _safe_target(target)

    if not isinstance(mr, dict):
        unknown.append({"field": "mr", "reason": "invalid_type"})
        return {"issues": issues, "unknown": unknown}

    _diagnose_merge_and_rebase(mr, mr_url, issues)
    _diagnose_discussions(discussions, mr_url, issues, unknown)
    _diagnose_approvals(approvals, mr_url, issues, unknown)
    _diagnose_ci(mr, pipeline, mr_url, issues)
    _diagnose_external_checks(checks, mr_url, issues, unknown)

    return {"issues": issues, "unknown": unknown}
