"""SHA-guarded GitHub and GitLab feature-branch publication for mirror-pr."""

from __future__ import annotations

from typing import Any

from . import mirror_pr_checks as checks
from . import mirror_pr_model as model
from .errors import EXIT_CONFLICT, EXIT_UNKNOWN, TGitError


def _unknown_write(message: str, **details: Any) -> TGitError:
    return TGitError(
        "mirror-pr-write-unknown", message, exit_code=EXIT_UNKNOWN,
        hint="Re-read the branch and resume the same op-id; never repeat blindly.",
        details=details,
    )


def _require_readback(observed: str | None, expected: str, message: str,
                      **details: Any) -> None:
    if observed != expected:
        raise TGitError(
            "mirror-pr-write-unverified", message, exit_code=EXIT_UNKNOWN,
            details={"expected": expected, "observed": observed, **details},
        )


def _record_gitlab_initial(ctx: model.MirrorContext, branches: dict[str, Any],
                           *, old_head: str, new_head: str) -> str | None:
    if "gitlab_initial_sha" in ctx.record:
        return ctx.record.get("gitlab_initial_sha")
    initial = branches["gitlab"]
    if initial not in (None, old_head, new_head):
        raise TGitError(
            "mirror-pr-branch-divergence",
            "The GitLab feature branch has unrelated history; diagnose before mirroring",
            exit_code=EXIT_CONFLICT,
            details={"gitlab_branch_sha": initial, "old_head_sha": old_head,
                     "new_head_sha": new_head},
        )
    ctx.persist(gitlab_initial_sha=initial)
    return initial


def _push_github(ctx: model.MirrorContext, adapter: Any, *, plan: dict[str, Any],
                 source_branch: str, old_head: str, new_head: str,
                 github_master: str, initial_gitlab: str | None,
                 branches: dict[str, Any]) -> None:
    gh_step = dict(ctx.steps.get("github_push") or {})
    if gh_step.get("attempted") and not gh_step.get("verified"):
        if branches["github"] == new_head:
            gh_step.update(verified=True, observed_sha=new_head)
            ctx.steps["github_push"] = gh_step
            ctx.persist(steps=ctx.steps)
            return
        raise _unknown_write(
            "A previous GitHub feature push was attempted and is not yet proven",
            branch=source_branch, observed=branches["github"], expected_new=new_head,
        )
    if gh_step.get("verified"):
        checks.check_sha_not_drifted(
            ref="github:" + source_branch, phase="after-github-push",
            expected=new_head, observed=branches["github"])
        return
    if new_head == old_head:
        checks.check_sha_not_drifted(
            ref="github:" + source_branch, phase="before-github-push",
            expected=old_head, observed=branches["github"])
        ctx.steps["github_push"] = {
            "attempted": False, "verified": True, "no_write": True,
            "expected_old_sha": old_head, "new_sha": new_head,
            "observed_sha": branches["github"],
        }
        ctx.persist(steps=ctx.steps)
        return
    if branches["github"] == new_head:
        checks.check_sha_not_drifted(
            ref="github:" + source_branch, phase="before-github-push",
            expected=new_head, observed=branches["github"])
        ctx.steps["github_push"] = {
            "attempted": False, "verified": True, "no_write": True,
            "expected_old_sha": old_head, "new_sha": new_head,
            "observed_sha": branches["github"],
        }
        ctx.persist(steps=ctx.steps)
        return
    checks.check_sha_not_drifted(
        ref="github:" + source_branch, phase="before-github-push",
        expected=old_head, observed=branches["github"])
    fresh_base = model.observe_base(
        adapter, ctx.base_branch, "before-github-push-write",
        expected_master_sha=github_master)
    ctx.checks["base_freshness_before_github_write"] = fresh_base
    fresh = model.branches(adapter, source_branch)
    checks.check_sha_not_drifted(
        ref="github:" + source_branch, phase="before-github-push-write",
        expected=old_head, observed=fresh["github"])
    checks.check_sha_not_drifted(
        ref="gitlab:" + source_branch, phase="before-github-push-write",
        expected=initial_gitlab, observed=fresh["gitlab"],
        allow_absent=initial_gitlab is None)
    ctx.steps["github_push"] = {
        "attempted": True, "verified": False,
        "expected_old_sha": old_head, "new_sha": new_head,
    }
    ctx.persist(status="in_progress", steps=ctx.steps)
    ctx.mark_attempted()
    adapter.push_github_feature(source_branch, old_head, new_head, plan=plan)
    after = model.branches(adapter, source_branch)
    _require_readback(after["github"], new_head,
                      "GitHub feature push did not read back at the expected commit",
                      branch=source_branch)
    ctx.steps["github_push"].update(verified=True, observed_sha=after["github"])
    ctx.persist(steps=ctx.steps)


def _push_gitlab(ctx: model.MirrorContext, adapter: Any, *, plan: dict[str, Any],
                 source_branch: str, old_head: str, new_head: str,
                 github_master: str, initial_gitlab: str | None,
                 branches: dict[str, Any]) -> None:
    checks.check_sha_not_drifted(
        ref="github:" + source_branch, phase="before-gitlab-push",
        expected=new_head, observed=branches["github"])
    gl_step = dict(ctx.steps.get("gitlab_push") or {})
    if gl_step.get("attempted") and not gl_step.get("verified"):
        if branches["gitlab"] == new_head:
            gl_step.update(verified=True, observed_sha=new_head)
            ctx.steps["gitlab_push"] = gl_step
            ctx.persist(steps=ctx.steps)
            return
        raise _unknown_write(
            "A previous GitLab feature push was attempted and is not yet proven",
            branch=source_branch, observed=branches["gitlab"], expected_new=new_head,
        )
    if gl_step.get("verified"):
        checks.check_sha_not_drifted(
            ref="gitlab:" + source_branch, phase="after-gitlab-push",
            expected=new_head, observed=branches["gitlab"])
        return
    if branches["gitlab"] == new_head:
        ctx.steps["gitlab_push"] = {
            "attempted": False, "verified": True, "no_write": True,
            "expected_old_sha": initial_gitlab, "new_sha": new_head,
            "observed_sha": branches["gitlab"],
        }
        ctx.persist(steps=ctx.steps)
        return
    if branches["gitlab"] not in (initial_gitlab, old_head):
        raise TGitError(
            "mirror-pr-branch-divergence",
            "The GitLab feature branch moved from its recorded initial revision",
            exit_code=EXIT_CONFLICT,
            details={"gitlab_branch_sha": branches["gitlab"],
                     "initial_gitlab_sha": initial_gitlab,
                     "old_head_sha": old_head, "new_head_sha": new_head},
        )
    checks.check_sha_not_drifted(
        ref="gitlab:" + source_branch, phase="before-gitlab-push",
        expected=initial_gitlab, observed=branches["gitlab"],
        allow_absent=initial_gitlab is None)
    fresh_base = model.observe_base(
        adapter, ctx.base_branch, "before-gitlab-push-write",
        expected_master_sha=github_master)
    ctx.checks["base_freshness_before_gitlab_write"] = fresh_base
    fresh = model.branches(adapter, source_branch)
    checks.check_sha_not_drifted(
        ref="github:" + source_branch, phase="before-gitlab-push-write",
        expected=new_head, observed=fresh["github"])
    checks.check_sha_not_drifted(
        ref="gitlab:" + source_branch, phase="before-gitlab-push-write",
        expected=initial_gitlab, observed=fresh["gitlab"],
        allow_absent=initial_gitlab is None)
    ctx.steps["gitlab_push"] = {
        "attempted": True, "verified": False,
        "expected_old_sha": initial_gitlab, "new_sha": new_head,
    }
    ctx.persist(status="in_progress", steps=ctx.steps)
    ctx.mark_attempted()
    adapter.push_gitlab_feature(
        source_branch, old_sha=initial_gitlab, new_sha=new_head,
        target_branch=ctx.base_branch, plan=plan)
    after = model.branches(adapter, source_branch)
    _require_readback(after["github"], new_head,
                      "GitHub feature branch drifted during GitLab push",
                      branch=source_branch)
    _require_readback(after["gitlab"], new_head,
                      "GitLab feature push did not read back at the expected commit",
                      branch=source_branch)
    ctx.steps["gitlab_push"].update(verified=True, observed_sha=after["gitlab"])
    ctx.persist(steps=ctx.steps)


def sync_feature_branches(ctx: model.MirrorContext, adapter: Any, *,
                          plan: dict[str, Any], github_master: str,
                          old_head: str, new_head: str, source_branch: str) -> None:
    """Step 3/4: publish both feature branches under exact leases and readback."""

    branch_base = model.observe_base(
        adapter, ctx.base_branch, "before-feature-branch",
        expected_master_sha=github_master)
    ctx.checks["base_freshness_before_feature"] = branch_base
    branches = model.branches(adapter, source_branch)
    initial_gitlab = _record_gitlab_initial(
        ctx, branches, old_head=old_head, new_head=new_head)
    _push_github(ctx, adapter, plan=plan, source_branch=source_branch,
                 old_head=old_head, new_head=new_head,
                 github_master=github_master, initial_gitlab=initial_gitlab,
                 branches=branches)

    gl_base = model.observe_base(
        adapter, ctx.base_branch, "before-gitlab-branch",
        expected_master_sha=github_master)
    ctx.checks["base_freshness_before_gitlab"] = gl_base
    branches = model.branches(adapter, source_branch)
    _push_gitlab(ctx, adapter, plan=plan, source_branch=source_branch,
                 old_head=old_head, new_head=new_head,
                 github_master=github_master,
                 initial_gitlab=initial_gitlab, branches=branches)
