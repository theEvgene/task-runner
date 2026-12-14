"""Current-head approval rules and GitLab merge status for overview."""

from typing import Any


MERGE_BLOCKERS = {
    "blocked_status", "ci_must_pass", "ci_still_running", "commits_status",
    "conflict", "discussions_not_resolved", "draft_status", "jira_association_missing",
    "locked_lfs_files", "locked_paths", "merge_request_blocked", "merge_time",
    "need_rebase", "not_approved", "not_open", "requested_changes",
    "security_policy_pipeline_check", "security_policy_violations",
    "status_checks_must_pass", "title_regex",
}


def parse_approvers(payload):
    entries = payload.get("approved_by") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return [], False
    names = []
    for entry in entries:
        user = entry.get("user") if isinstance(entry, dict) else None
        name = user.get("username") if isinstance(user, dict) else None
        if isinstance(name, str) and name.strip():
            names.append(name)
    return names, len(names) == len(entries)


def readiness(mr, mr_after, sha, after_sha, approved_by, approvers_valid, rules_raw):
    stable = bool(after_sha and after_sha == sha)
    rules = rules_raw.get("rules") if isinstance(rules_raw, dict) else None
    rules_valid = isinstance(rules, list) and all(
        isinstance(r, dict) and isinstance(r.get("name"), str)
        and type(r.get("approvals_required")) is int and type(r.get("approved")) is bool
        for r in rules
    )
    approval_evidence = {
        "sha": sha if stable else None,
        "approvers": approved_by if stable and approvers_valid else None,
        "required_rules": [{"name": r["name"], "satisfied": r["approved"]} for r in rules if r["approvals_required"] > 0] if stable and rules_valid else None,
        "reason": "mr_sha_changed" if not stable else ("approval_evidence_incomplete" if not approvers_valid or not rules_valid else None),
    }
    status = mr.get("detailed_merge_status")
    if not stable:
        mergeability = {"mergeable": None, "block_reason": None, "reason": "mr_sha_changed"}
    elif status != mr_after.get("detailed_merge_status"):
        mergeability = {"mergeable": None, "block_reason": None, "reason": "merge_status_changed"}
    elif isinstance(status, str) and status in MERGE_BLOCKERS:
        mergeability = {"mergeable": False, "block_reason": status, "reason": None}
    elif status == "mergeable":
        mergeability = {"mergeable": True, "block_reason": None, "reason": None}
    else:
        mergeability = {"mergeable": None, "block_reason": None, "reason": "merge_status_unknown"}
    mergeability["sha"] = sha if stable else None
    return approval_evidence, mergeability


def summarize_discussion_threads(
    raw_discussions: list[dict[str, Any]],
    pagination_completeness: dict[str, Any],
) -> tuple[dict[str, Any], bool, list[str]]:
    """Compute compact unresolved resolvable-thread presence/count with zero note bodies."""
    extra_reasons: list[str] = []
    ambiguous = False
    unresolved_count = 0
    resolvable_count = 0
    non_resolvable_count = 0

    for disc in raw_discussions:
        if not isinstance(disc, dict):
            ambiguous = True
            continue
        notes_raw = [n for n in (disc.get("notes") or []) if isinstance(n, dict)]
        if any("resolvable" in n and type(n["resolvable"]) is not bool for n in notes_raw):
            ambiguous = True
            continue
        resolvable = [n for n in notes_raw if n.get("resolvable") is True]
        if not resolvable:
            non_resolvable_count += 1
            continue
        resolvable_count += 1
        states = [n.get("resolved") for n in resolvable]
        if any(type(st) is not bool for st in states):
            ambiguous = True
            continue
        if any(st is False for st in states):
            unresolved_count += 1

    if ambiguous:
        extra_reasons.append("non_boolean_resolved_state")
    complete = bool(pagination_completeness.get("comprehensive", False)) and not ambiguous
    if not complete:
        return (
            {
                "status": "unknown",
                "complete": False,
                "has_unresolved": None,
                "unresolved_count": None,
                "resolvable_count": None,
                "total_discussions_seen": len(raw_discussions),
            },
            False,
            extra_reasons,
        )
    return (
        {
            "status": "known",
            "complete": True,
            "has_unresolved": unresolved_count > 0,
            "unresolved_count": unresolved_count,
            "resolvable_count": resolvable_count,
            "total_discussions": resolvable_count,
            "non_resolvable_count": non_resolvable_count,
        },
        True,
        extra_reasons,
    )
