"""Current-head approval rules and GitLab merge status for overview."""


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
    known_blockers = {"status_checks_must_pass", "not_approved", "discussions_not_resolved", "ci_must_pass", "ci_still_running", "conflict", "draft_status", "blocked_status", "need_rebase", "merge_request_blocked", "locked_paths"}
    if not stable:
        mergeability = {"mergeable": None, "block_reason": None, "reason": "mr_sha_changed"}
    elif status != mr_after.get("detailed_merge_status"):
        mergeability = {"mergeable": None, "block_reason": None, "reason": "merge_status_changed"}
    elif isinstance(status, str) and status in known_blockers:
        mergeability = {"mergeable": False, "block_reason": status, "reason": None}
    elif status == "mergeable":
        mergeability = {"mergeable": True, "block_reason": None, "reason": None}
    else:
        mergeability = {"mergeable": None, "block_reason": None, "reason": "merge_status_unknown"}
    mergeability["sha"] = sha if stable else None
    return approval_evidence, mergeability
