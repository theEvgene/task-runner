"""MR creation, provider readback, equivalence gate, and Draft/Ready handling."""

from __future__ import annotations

from typing import Any

from . import mirror_pr_checks as checks
from . import mirror_pr_model as model
from .errors import (EXIT_BLOCKED, EXIT_CONFLICT, EXIT_OK, EXIT_UNKNOWN,
                     TGitError, next_action)


def _validate_mr(mr: Any, message: str) -> dict[str, Any]:
    if not isinstance(mr, dict) or not isinstance(mr.get("url"), str) or not mr["url"]:
        raise TGitError("mirror-pr-mr-invalid", message, exit_code=EXIT_UNKNOWN)
    return mr


def _find_or_create_mr(ctx: model.MirrorContext, adapter: Any, *,
                       pr: dict[str, Any], new_head: str,
                       source_branch: str) -> dict[str, Any]:
    mr = adapter.find_gitlab_mr(source_branch, ctx.base_branch)
    if mr is not None:
        mr = _validate_mr(mr, "Existing GitLab MR observation is malformed")
        ctx.state["mr"] = mr
        previous = ctx.steps.get("mr") if isinstance(ctx.steps.get("mr"), dict) else {}
        ctx.steps["mr"] = {
            "attempted": bool(previous.get("attempted")),
            "verified": True, "url": mr["url"], "created": False,
            "draft": bool(mr.get("draft")),
        }
        ctx.persist(mr=mr, steps=ctx.steps)
        return mr
    if ctx.record.get("mr_create_attempted"):
        raise TGitError(
            "mirror-pr-mr-create-unknown",
            "An earlier MR create was attempted but no open MR exists; refusing a duplicate create",
            exit_code=EXIT_UNKNOWN,
            hint="Inspect the GitLab project by source/target branch, then resume readback only.",
            details={"source_branch": source_branch, "target_branch": ctx.base_branch},
        )
    ctx.steps["mr"] = {"attempted": True, "verified": False, "created": True}
    ctx.persist(mr_create_attempted=True, status="in_progress", steps=ctx.steps)
    ctx.mark_attempted()
    created = adapter.create_gitlab_mr(
        source_branch=source_branch, target_branch=ctx.base_branch,
        expected_sha=new_head, title=pr["title"], description=pr["body"],
        draft=True)
    mr = _validate_mr(created, "Created MR lacks a canonical URL")
    ctx.state["mr"] = mr
    ctx.steps["mr"] = {
        "attempted": True, "verified": True, "url": mr["url"],
        "created": True, "draft": bool(mr.get("draft")),
    }
    ctx.persist(mr=mr, steps=ctx.steps)
    return mr


def _observe_and_check(ctx: model.MirrorContext, adapter: Any, *,
                       pr: dict[str, Any], mr: dict[str, Any],
                       plan: dict[str, Any], github_master: str,
                       new_head: str) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    observed = adapter.observe_mirror(pr, mr, plan=plan)
    if not isinstance(observed, dict) \
            or not isinstance(observed.get("github"), dict) \
            or not isinstance(observed.get("gitlab"), dict):
        raise TGitError("mirror-pr-observe-invalid",
                        "Provider mirror observation is malformed", exit_code=EXIT_UNKNOWN)
    gh_row, gl_row = observed["github"], observed["gitlab"]
    gh_head = model.req_sha(gh_row.get("head_sha"), "github.head_sha")
    gl_head = model.req_sha(gl_row.get("head_sha"), "gitlab.head_sha")
    checks.check_sha_not_drifted(ref="github-pr", phase="observe-mirror",
                                 expected=new_head, observed=gh_head)
    checks.check_sha_not_drifted(ref="gitlab-mr", phase="observe-mirror",
                                 expected=new_head, observed=gl_head)
    for side, row in (("github", gh_row), ("gitlab", gl_row)):
        base_sha = row.get("base_sha")
        if base_sha is not None and base_sha != github_master:
            raise TGitError(
                "mirror-pr-stale-base",
                f"{side} side is not based on the fresh canonical base",
                exit_code=EXIT_CONFLICT,
                details={"side": side, "observed_base_sha": base_sha,
                         "expected_base_sha": github_master},
            )
    expected_cs = plan["change_set_after"]
    for side, row in (("github", gh_row), ("gitlab", gl_row)):
        cs = row.get("change_set")
        if not isinstance(cs, dict):
            raise TGitError("mirror-pr-change-set-invalid",
                            f"{side} change set observation is missing",
                            exit_code=EXIT_UNKNOWN)
        checks.check_extraneous_changes(
            expected_paths=expected_cs["paths"],
            observed_paths=cs.get("paths", []),
            expected_digest=expected_cs["digest"],
            observed_digest=cs.get("digest"),
            label=f"{side}-change-set",
        )
    gh_side = {
        "head_sha": gh_head, "base_sha": gh_row.get("base_sha"),
        "tree_sha": gh_row.get("tree_sha"),
        "base_tree_sha": gh_row.get("base_tree_sha"),
        "change_set": gh_row.get("change_set"),
    }
    gl_side = {
        "head_sha": gl_head, "base_sha": gl_row.get("base_sha"),
        "tree_sha": gl_row.get("tree_sha"),
        "base_tree_sha": gl_row.get("base_tree_sha"),
        "change_set": gl_row.get("change_set"),
    }
    equivalence = checks.check_content_equivalence(gh_side, gl_side)
    ctx.checks["provider_composition"] = {
        "ok": True, "paths": expected_cs["paths"], "digest": expected_cs["digest"]}
    ctx.checks["provider_equivalence"] = equivalence
    conflicts: list[str] = []
    if gl_row.get("conflicts"):
        conflicts.append("gitlab-reported-conflicts")
    if gl_row.get("has_conflicts") is True:
        conflicts.append("gitlab-has-conflicts")
    if gh_row.get("has_conflicts") is True:
        conflicts.append("github-has-conflicts")
    if str(gl_row.get("merge_status") or "").lower() in ("conflict", "cannot_be_merged"):
        conflicts.append("gitlab-merge-status-conflict")
    pipeline = gl_row.get("ci") if isinstance(gl_row.get("ci"), dict) else {"state": "none"}
    github_ci = gh_row.get("ci") if isinstance(gh_row.get("ci"), dict) else {"state": "none"}
    gate = checks.assess_ready(
        equivalence=equivalence, composition_ok=True, conflicts=conflicts,
        pipeline=pipeline, github_ci=github_ci)
    ctx.checks["ready_gate"] = gate
    ctx.checks["conflicts"] = conflicts
    return pipeline, conflicts, gate


def _read_mr_after(ctx: model.MirrorContext, adapter: Any,
                   source_branch: str) -> dict[str, Any]:
    fresh = adapter.find_gitlab_mr(source_branch, ctx.base_branch)
    if fresh is not None:
        _validate_mr(fresh, "Fresh GitLab MR readback is malformed")
    return fresh


def _set_draft(ctx: model.MirrorContext, adapter: Any, *, mr: dict[str, Any],
               source_branch: str, draft: bool) -> dict[str, Any]:
    step = dict(ctx.steps.get("ready") or {})
    if step.get("attempted") and not step.get("verified"):
        fresh = _read_mr_after(ctx, adapter, source_branch)
        if not isinstance(fresh, dict) or bool(fresh.get("draft")) is not draft:
            raise TGitError(
                "mirror-pr-write-unknown",
                "A previous Draft/Ready transition is not yet proven by readback",
                exit_code=EXIT_UNKNOWN,
                details={"mr": fresh, "expected_draft": draft},
            )
        step.update(verified=True, observed_draft=draft)
        ctx.steps["ready"] = step
        ctx.state["mr"] = fresh
        ctx.persist(mr=fresh, steps=ctx.steps)
        return fresh
    ctx.steps["ready"] = {
        "attempted": True, "verified": False, "draft": draft, "mr_url": mr["url"],
    }
    ctx.persist(status="in_progress", steps=ctx.steps)
    ctx.mark_attempted()
    adapter.set_gitlab_mr_draft(mr["url"], draft=draft)
    fresh = _read_mr_after(ctx, adapter, source_branch)
    if not isinstance(fresh, dict) or bool(fresh.get("draft")) is not draft:
        raise TGitError(
            "mirror-pr-write-unverified",
            "Draft transition did not read back with the expected state",
            exit_code=EXIT_UNKNOWN,
            details={"mr": fresh, "expected_draft": draft},
        )
    ctx.steps["ready"] = {
        **ctx.steps["ready"], "verified": True, "observed_draft": draft,
    }
    ctx.state["mr"] = fresh
    ctx.persist(mr=fresh, steps=ctx.steps)
    return fresh


def publish_mr(ctx: model.MirrorContext, adapter: Any, *, plan: dict[str, Any],
               pr: dict[str, Any], github_master: str, old_head: str,
               new_head: str, source_branch: str) -> tuple[dict[str, Any], int]:
    """Step 5-7: publish the MR, prove equivalence, then gate Draft/Ready."""

    publish_base = model.observe_base(
        adapter, ctx.base_branch, "before-mr-publish",
        expected_master_sha=github_master)
    ctx.checks["base_freshness_before_mr"] = publish_base
    ready_branches = model.branches(adapter, source_branch)
    checks.check_sha_not_drifted(
        ref="github:" + source_branch, phase="before-mr-publish",
        expected=new_head, observed=ready_branches["github"])
    checks.check_sha_not_drifted(
        ref="gitlab:" + source_branch, phase="before-mr-publish",
        expected=new_head, observed=ready_branches["gitlab"])

    mr = _find_or_create_mr(ctx, adapter, pr=pr, new_head=new_head,
                            source_branch=source_branch)
    pipeline, conflicts, gate = _observe_and_check(
        ctx, adapter, pr=pr, mr=mr, plan=plan, github_master=github_master,
        new_head=new_head)

    if ctx.mode == model.MODE_READY_IF_CLEAN:
        if not gate["allowed"]:
            if mr.get("draft") is not True:
                raise TGitError(
                    "mirror-pr-draft-removal-forbidden",
                    "The existing MR is not Draft and ready-if-clean preconditions are not met",
                    exit_code=EXIT_BLOCKED, details={"gate": gate},
                )
            result = {
                "schema": model.SCHEMA, "command": "mirror-pr", "op_id": ctx.op_id,
                "ok": False, "exit_code": EXIT_BLOCKED, "outcome": "draft_only",
                "mode": ctx.mode, "ready_blocked": True, "pr": pr, "mr": mr,
                "links": {"github_pr": pr["url"], "gitlab_mr": mr["url"]},
                "plan": plan, "checks": ctx.checks, "steps": ctx.steps,
                "resumed": ctx.state["resumed"], "cached": False,
                "next_actions": [next_action(
                    "resume", "t-git mirror-pr",
                    "MR remains Draft; resolve ready-if-clean blockers and resume the same op-id",
                    op_id=ctx.op_id)],
            }
            ctx.persist(status="blocked", result=result, steps=ctx.steps)
            return result, EXIT_BLOCKED
        checks.require_ready_transition(gate)
        if mr.get("draft") is True:
            mr = _set_draft(ctx, adapter, mr=mr, source_branch=source_branch, draft=False)
        else:
            ctx.steps["ready"] = {
                "attempted": bool((ctx.steps.get("ready") or {}).get("attempted")),
                "verified": True, "no_write": True, "draft": False, "mr_url": mr["url"],
            }
            ctx.persist(steps=ctx.steps)
    else:
        if mr.get("draft") is not True:
            checks.require_ready_transition(gate)
            mr = _set_draft(ctx, adapter, mr=mr, source_branch=source_branch, draft=True)

    ctx.state["mr"] = mr
    ctx.state["steps"] = ctx.steps
    ctx.state["checks"] = ctx.checks
    ready_applied = ctx.mode == model.MODE_READY_IF_CLEAN and mr.get("draft") is False
    result = {
        "schema": model.SCHEMA,
        "command": "mirror-pr",
        "op_id": ctx.op_id,
        "ok": True,
        "exit_code": EXIT_OK,
        "outcome": "mirrored",
        "mode": ctx.mode,
        "ready_applied": ready_applied,
        "draft": bool(mr.get("draft")),
        "pr": pr,
        "mr": mr,
        "links": {"github_pr": pr["url"], "gitlab_mr": mr["url"]},
        "sync": {
            "gitlab_master_sha": ctx.checks["base_freshness"]["gitlab_master_sha"],
            "github_master_sha": github_master,
            "old_head_sha": old_head,
            "new_head_sha": new_head,
            "squash": bool(plan.get("squash", ctx.squash)),
        },
        "plan": plan,
        "checks": ctx.checks,
        "steps": ctx.steps,
        "pipeline": pipeline,
        "resumed": ctx.state["resumed"],
        "cached": False,
        "next_actions": (
            [next_action("review", "t-gitlab merge-mr",
                         "Run canonical GitLab merge checks; mirror completion stays a separate guarded step",
                         url=mr["url"])] if ctx.mode == model.MODE_READY_IF_CLEAN else
            [next_action("ready", "t-git mirror-pr",
                         "Run a new ready-if-clean operation with a fresh --op-id when the Draft MR is clean",
                         pr=pr["url"])]
        ),
    }
    ctx.persist(status="completed", result=result, steps=ctx.steps, mr=mr)
    return result, EXIT_OK
