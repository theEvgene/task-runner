"""MR readback identity checks and Draft/Ready transitions for mirror-pr."""

from __future__ import annotations

from typing import Any

from . import mirror_pr_checks as checks
from . import mirror_pr_model as model
from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_UNKNOWN, TGitError


def _validate_mr(mr: Any, message: str) -> dict[str, Any]:
    if not isinstance(mr, dict) or not isinstance(mr.get("url"), str) or not mr["url"]:
        raise TGitError("mirror-pr-mr-invalid", message, exit_code=EXIT_UNKNOWN)
    return mr


def _read_mr_after(ctx: model.MirrorContext, adapter: Any,
                   source_branch: str) -> dict[str, Any]:
    fresh = adapter.find_gitlab_mr(source_branch, ctx.base_branch)
    if fresh is not None:
        _validate_mr(fresh, "Fresh GitLab MR readback is malformed")
    return fresh


def _mr_mismatches(mr: Any, *, expected_url: str, source_branch: str,
                   base_branch: str, expected_head: str,
                   expected_draft: bool, base_sha: str | None) -> list[str]:
    if not isinstance(mr, dict):
        return ["mr"]
    mismatches: list[str] = []
    if mr.get("url") != expected_url:
        mismatches.append("url")
    if mr.get("source_branch") != source_branch:
        mismatches.append("source_branch")
    if mr.get("target_branch") != base_branch:
        mismatches.append("target_branch")
    if mr.get("head_sha") != expected_head:
        mismatches.append("head_sha")
    if mr.get("draft") is not expected_draft:
        mismatches.append("draft")
    if base_sha is None or mr.get("base_sha") != base_sha:
        mismatches.append("base_sha")
    return mismatches


def _require_mr_observation(mr: Any, *, phase: str, expected_url: str,
                            source_branch: str, base_branch: str,
                            expected_head: str, expected_draft: bool,
                            base_sha: str | None,
                            after_write: bool = False) -> dict[str, Any]:
    mismatches = _mr_mismatches(
        mr, expected_url=expected_url, source_branch=source_branch,
        base_branch=base_branch, expected_head=expected_head,
        expected_draft=expected_draft, base_sha=base_sha)
    if not mismatches:
        return mr
    details = {
        "phase": phase,
        "mismatches": mismatches,
        "expected": {
            "url": expected_url, "source_branch": source_branch,
            "target_branch": base_branch, "head_sha": expected_head,
            "draft": expected_draft, "base_sha": base_sha,
        },
        "observed": mr if isinstance(mr, dict) else None,
    }
    if after_write:
        raise TGitError(
            "mirror-pr-write-unverified",
            "MR readback does not match the expected URL, SHA, base and draft flag",
            exit_code=EXIT_UNKNOWN, details=details,
        )
    if "head_sha" in mismatches:
        raise TGitError(
            "mirror-pr-sha-drift",
            "The actual MR head SHA drifted before the transition; no write was sent",
            exit_code=EXIT_CONFLICT, details=details,
        )
    raise TGitError(
        "mirror-pr-mr-identity-mismatch",
        "The actual MR identity, base or draft state drifted before the transition",
        exit_code=EXIT_CONFLICT, details=details,
    )


def _precheck_transition(ctx: model.MirrorContext, adapter: Any, *,
                         mr: dict[str, Any], source_branch: str,
                         expected_head: str, github_master: str,
                         expected_draft: bool,
                         transition: str) -> dict[str, Any]:
    phase = f"before-{transition}-write"
    base = model.observe_base(
        adapter, ctx.base_branch, phase, expected_master_sha=github_master)
    branches = model.branches(adapter, source_branch)
    for side in ("github", "gitlab"):
        checks.check_sha_not_drifted(
            ref=f"{side}:{source_branch}", phase=phase,
            expected=expected_head, observed=branches[side])
    fresh = _read_mr_after(ctx, adapter, source_branch)
    _require_mr_observation(
        fresh, phase=phase, expected_url=mr["url"],
        source_branch=source_branch, base_branch=ctx.base_branch,
        expected_head=expected_head, expected_draft=expected_draft,
        base_sha=github_master)
    ctx.checks[f"base_freshness_before_{transition}_write"] = base
    ctx.checks[f"branches_before_{transition}_write"] = branches
    ctx.checks[f"mr_before_{transition}_write"] = fresh
    return fresh


def _postcheck_transition(ctx: model.MirrorContext, adapter: Any, *,
                          expected_url: str, source_branch: str,
                          expected_head: str, github_master: str,
                          expected_draft: bool,
                          transition: str) -> dict[str, Any]:
    phase = f"after-{transition}-write"
    try:
        fresh = _read_mr_after(ctx, adapter, source_branch)
    except TGitError as error:
        raise TGitError(
            "mirror-pr-write-unverified",
            "MR readback failed after the Draft/Ready transition",
            exit_code=EXIT_UNKNOWN,
            details={"phase": phase, "cause": error.code,
                     "cause_details": error.details},
        ) from error
    _require_mr_observation(
        fresh, phase=phase, expected_url=expected_url,
        source_branch=source_branch, base_branch=ctx.base_branch,
        expected_head=expected_head, expected_draft=expected_draft,
        base_sha=github_master, after_write=True)
    try:
        base = model.observe_base(
            adapter, ctx.base_branch, phase,
            expected_master_sha=github_master)
        branches = model.branches(adapter, source_branch)
    except TGitError as error:
        raise TGitError(
            "mirror-pr-write-unverified",
            "Base or feature readback failed after the Draft/Ready transition",
            exit_code=EXIT_UNKNOWN,
            details={"phase": phase, "cause": error.code,
                     "cause_details": error.details},
        ) from error
    for side in ("github", "gitlab"):
        if branches[side] != expected_head:
            raise TGitError(
                "mirror-pr-write-unverified",
                "Feature head drifted during the Draft/Ready transition",
                exit_code=EXIT_UNKNOWN,
                details={"phase": phase, "side": side,
                         "expected": expected_head,
                         "observed": branches[side], "mr": fresh},
            )
    ctx.checks[f"base_freshness_after_{transition}_write"] = base
    ctx.checks[f"branches_after_{transition}_write"] = branches
    ctx.checks[f"mr_after_{transition}_write"] = fresh
    return fresh


def _reconcile_pending_transition(ctx: model.MirrorContext, adapter: Any, *,
                                  source_branch: str, new_head: str,
                                  github_master: str) -> dict[str, Any] | None:
    step = ctx.steps.get("ready")
    if not isinstance(step, dict) or step.get("attempted") is not True \
            or step.get("verified") is True:
        return None
    phase = "reconcile-pending-transition"
    attempted_url = step.get("mr_url")
    desired_draft = step.get("draft")

    def unknown(message: str, **details: Any) -> None:
        raise TGitError("mirror-pr-write-unknown", message,
                        exit_code=EXIT_UNKNOWN, details=details)

    if not isinstance(attempted_url, str) or not attempted_url:
        unknown("Previous Draft/Ready transition has no persisted MR URL",
                phase=phase, step=step)
    if not isinstance(desired_draft, bool):
        unknown("Previous Draft/Ready transition has no persisted desired draft flag",
                phase=phase, attempted_url=attempted_url, step=step)
    try:
        base = model.observe_base(
            adapter, ctx.base_branch, phase,
            expected_master_sha=github_master)
        branches = model.branches(adapter, source_branch)
        fresh = _read_mr_after(ctx, adapter, source_branch)
    except TGitError as error:
        raise TGitError(
            "mirror-pr-write-unknown",
            "A previous Draft/Ready transition could not be proven by fresh readback",
            exit_code=EXIT_UNKNOWN,
            details={"phase": phase, "attempted_url": attempted_url,
                     "expected_draft": desired_draft, "cause": error.code,
                     "cause_details": error.details},
        ) from error
    mismatches = _mr_mismatches(
        fresh, expected_url=attempted_url, source_branch=source_branch,
        base_branch=ctx.base_branch, expected_head=new_head,
        expected_draft=desired_draft, base_sha=github_master)
    branch_mismatches = {
        side: {"expected": new_head, "observed": branches[side]}
        for side in ("github", "gitlab") if branches[side] != new_head
    }
    if mismatches or branch_mismatches:
        unknown("A previous Draft/Ready transition is not proven by fresh readback",
                phase=phase, attempted_url=attempted_url,
                expected_draft=desired_draft, expected_head=new_head,
                base_sha=github_master, mismatches=mismatches,
                branch_mismatches=branch_mismatches,
                observed_mr=fresh if isinstance(fresh, dict) else None)
    step = dict(step)
    step.update(verified=True, observed_draft=desired_draft)
    ctx.steps["ready"] = step
    ctx.checks["pending_transition_reconciliation"] = {
        "phase": phase, "base": base, "branches": branches,
        "expected_url": attempted_url, "expected_draft": desired_draft,
        "mr": fresh,
    }
    ctx.persist(steps=ctx.steps)
    return fresh


def _set_draft(ctx: model.MirrorContext, adapter: Any, *, mr: dict[str, Any],
               source_branch: str, draft: bool, new_head: str,
               github_master: str) -> dict[str, Any]:
    transition = "draft" if draft else "ready"
    step = ctx.steps.get("ready") or {}
    if isinstance(step, dict) and step.get("attempted") \
            and not step.get("verified"):
        if step.get("draft") is not draft:
            raise TGitError(
                "mirror-pr-write-unknown",
                "A previous Draft/Ready transition targets a different draft state",
                exit_code=EXIT_UNKNOWN,
                details={"step": step, "expected_draft": draft},
            )
        fresh = _reconcile_pending_transition(
            ctx, adapter, source_branch=source_branch, new_head=new_head,
            github_master=github_master)
        if fresh is not None:
            ctx.state["mr"] = fresh
            return fresh
    fresh_before = _precheck_transition(
        ctx, adapter, mr=mr, source_branch=source_branch,
        expected_head=new_head, github_master=github_master,
        expected_draft=not draft, transition=transition)
    ctx.steps["ready"] = {
        "attempted": True, "verified": False, "draft": draft,
        "mr_url": fresh_before["url"],
    }
    ctx.persist(status="in_progress", steps=ctx.steps)
    ctx.mark_attempted()
    adapter.set_gitlab_mr_draft(fresh_before["url"], draft=draft)
    fresh = _postcheck_transition(
        ctx, adapter, expected_url=fresh_before["url"],
        source_branch=source_branch, expected_head=new_head,
        github_master=github_master, expected_draft=draft,
        transition=transition)
    ctx.steps["ready"] = {
        **ctx.steps["ready"], "verified": True, "observed_draft": draft,
    }
    ctx.state["mr"] = fresh
    ctx.persist(mr=fresh, steps=ctx.steps)
    return fresh
