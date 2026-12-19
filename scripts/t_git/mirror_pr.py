"""High-level t-git mirror-pr: GitHub PR -> GitLab Draft/Ready MR.

The orchestrator is provider-agnostic: an injected adapter supplies fresh
readbacks and narrowly scoped writes, while this module owns the canonical
base model, mandatory checks, durable op-id journal, idempotent resume, and
the Ready precondition. All mutations are fail-closed and verified by
readback.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from t_gitlab.models import TGitlabError, validate_op_id
from t_gitlab.state import StateStore

from .errors import (EXIT_BLOCKED, EXIT_CONFLICT, EXIT_INVALID, EXIT_OK,
                     EXIT_UNKNOWN, TGitError)
from .mirror_pr_branches import sync_feature_branches
from .mirror_pr_checks import verify_base_freshness
from .mirror_pr_model import (DEFAULT_BASE_BRANCH, MODE_DRAFT,
                              MODE_READY_IF_CLEAN, SCHEMA, MirrorContext,
                              binding, digest, evaluate_plan, failure_result,
                              normalize_plan, normalize_pr, read_base)
from .mirror_pr_model import observe_base as model_observe_base
from .mirror_pr_publish import publish_mr
from .retain_source import state_directory

_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _plan_only(adapter: Any, *, op_id: str, mode: str, squash: bool,
               base_branch: str) -> tuple[dict[str, Any], int]:
    state: dict[str, Any] = {"steps": {}, "checks": {}}
    try:
        pr = normalize_pr(adapter.read_pr())
        state["pr"] = pr
        if pr["target_branch"] != base_branch:
            raise TGitError("mirror-pr-target-branch-invalid",
                            f"PR target branch must be the canonical base '{base_branch}'",
                            exit_code=EXIT_INVALID,
                            details={"target_branch": pr["target_branch"],
                                     "base_branch": base_branch})
        raw_base = read_base(adapter, base_branch, "plan")
        base = verify_base_freshness(
            phase="plan", gitlab_master_sha=raw_base["gitlab_master_sha"],
            github_master_sha=raw_base["github_master_sha"],
            expected_master_sha=None, branch=base_branch)
        state["checks"]["base_freshness"] = base
        old_base = pr["merge_base_sha"]
        raw_plan = adapter.prepare_feature(
            pr, old_base_sha=old_base, new_base_sha=base["github_master_sha"],
            squash=squash)
        plan = normalize_plan(raw_plan, pr=pr, old_base=old_base,
                              new_base=base["github_master_sha"], squash=squash)
        state["plan"] = plan
        evidence = evaluate_plan(plan, squash=squash)
        state["checks"].update(evidence)
        return {
            "schema": SCHEMA, "command": "mirror-pr", "op_id": op_id, "ok": True,
            "exit_code": EXIT_OK, "planned": True, "outcome": "planned", "mode": mode,
            "pr": pr, "plan": plan, "checks": state["checks"], "steps": {
                "base_sync": "required" if base["gitlab_master_sha"] != pr["base_sha"] else "none",
                "feature_rewrite": "squash" if squash else "rebase",
                "github_feature": plan["new_head_sha"],
                "gitlab_feature": plan["new_head_sha"],
                "mr": "Draft" if mode == MODE_DRAFT else "Draft then Ready if clean",
            }, "resumed": False, "cached": False, "next_actions": [],
        }, EXIT_OK
    except TGitError as error:
        return failure_result(state, error, op_id=op_id, mode=mode,
                              attempted=False), error.exit_code


def _validate_arguments(op_id: Any, mode: Any, squash: Any,
                        base_branch: Any) -> None:
    try:
        if not isinstance(op_id, str) or validate_op_id(op_id) != op_id:
            raise TGitError("invalid_op_id",
                            "--op-id must be exact, without surrounding whitespace",
                            exit_code=EXIT_INVALID)
    except TGitlabError as error:
        raise TGitError(error.code, error.message, exit_code=EXIT_INVALID) from error
    if mode not in (MODE_DRAFT, MODE_READY_IF_CLEAN):
        raise TGitError("mirror-pr-mode-invalid", "mode must be draft or ready-if-clean",
                        exit_code=EXIT_INVALID)
    if type(squash) is not bool:
        raise TGitError("mirror-pr-invalid-squash", "squash must be boolean",
                        exit_code=EXIT_INVALID)
    if not isinstance(base_branch, str) or not base_branch or ".." in base_branch:
        raise TGitError("mirror-pr-base-branch-invalid", "base branch is invalid",
                        exit_code=EXIT_INVALID)


def _prepare_plan(ctx: MirrorContext, adapter: Any, *, pr: dict[str, Any],
                  github_master: str, squash: bool) -> dict[str, Any]:
    old_base = pr["merge_base_sha"]
    plan = ctx.state.get("plan")
    if plan is None:
        raw_plan = adapter.prepare_feature(
            pr, old_base_sha=old_base, new_base_sha=github_master, squash=squash)
        plan = normalize_plan(raw_plan, pr=pr, old_base=old_base,
                              new_base=github_master, squash=squash)
        evidence = evaluate_plan(plan, squash=squash)
        ctx.checks.update(evidence)
        ctx.steps["prepare"] = {
            "verified": True, "new_head_sha": plan["new_head_sha"],
            "squash": bool(squash),
        }
        ctx.state["plan"] = plan
        ctx.persist(plan=plan, status="in_progress", steps=ctx.steps)
        return plan
    current_head = pr["head_sha"]
    if current_head not in (plan.get("old_head_sha"), plan.get("new_head_sha")):
        raise TGitError(
            "mirror-pr-sha-drift",
            "PR head drifted from the saved operation plan",
            exit_code=EXIT_CONFLICT,
            details={"expected": [plan.get("old_head_sha"), plan.get("new_head_sha")],
                     "observed": current_head},
        )
    effective_squash = bool(plan.get("squash", squash))
    evidence = evaluate_plan(plan, squash=effective_squash)
    ctx.checks.update(evidence)
    ctx.steps["prepare"] = {
        "verified": True, "new_head_sha": plan["new_head_sha"],
        "squash": effective_squash,
    }
    return plan


def _sync_or_verify_base(ctx: MirrorContext, adapter: Any, *,
                         expected_base: str | None) -> dict[str, Any]:
    first = read_base(adapter, ctx.base_branch, "before-base-sync",
                      expected_master_sha=expected_base)
    ctx.checks["base_freshness"] = first
    if first["needs_sync"]:
        prior = ctx.steps.get("base_sync") if isinstance(ctx.steps.get("base_sync"), dict) else {}
        if bool(prior.get("attempted")) and not bool(prior.get("verified")):
            raise TGitError(
                "mirror-pr-base-sync-unproven",
                "Previous GitHub base sync outcome is unknown and readback did not confirm it; "
                "refusing blind repeat to avoid overwriting base branch",
                exit_code=EXIT_UNKNOWN,
                details={"from_sha": prior.get("from_sha"), "to_sha": prior.get("to_sha"),
                         "observed_github_sha": first["github_master_sha"],
                         "observed_gitlab_sha": first["gitlab_master_sha"]},
            )
        ctx.steps["base_sync"] = {
            "attempted": True, "verified": False,
            "from_sha": first["github_master_sha"],
            "to_sha": first["gitlab_master_sha"],
        }
        ctx.persist(status="in_progress", steps=ctx.steps)
        ctx.mark_attempted()
        adapter.sync_github_base(
            expected_sha=first["gitlab_master_sha"],
            observed_old_sha=first["github_master_sha"])
        after_sync = model_observe_base(
            adapter, ctx.base_branch, "after-base-sync",
            expected_master_sha=first["gitlab_master_sha"])
        ctx.checks["base_freshness"] = after_sync
        ctx.steps["base_sync"].update(
            verified=True, observed_sha=after_sync["github_master_sha"])
        ctx.persist(steps=ctx.steps)
        return after_sync
    verified = verify_base_freshness(
        phase="before-base-sync",
        gitlab_master_sha=first["gitlab_master_sha"],
        github_master_sha=first["github_master_sha"],
        expected_master_sha=expected_base, branch=ctx.base_branch)
    ctx.checks["base_freshness"] = verified
    prior = ctx.steps.get("base_sync") if isinstance(ctx.steps.get("base_sync"), dict) else {}
    recovered = bool(prior.get("attempted")) and not bool(prior.get("verified"))
    if recovered:
        prior_to = prior.get("to_sha")
        if (not isinstance(prior_to, str) or not _SHA.fullmatch(prior_to)
                or first["github_master_sha"] != prior_to
                or first["gitlab_master_sha"] != prior_to):
            raise TGitError(
                "mirror-pr-base-sync-unproven",
                "Previous GitHub base sync outcome is unknown and readback did not "
                "confirm its exact target; refusing recovery by readback",
                exit_code=EXIT_UNKNOWN,
                details={"from_sha": prior.get("from_sha"), "to_sha": prior.get("to_sha"),
                         "observed_github_sha": first["github_master_sha"],
                         "observed_gitlab_sha": first["gitlab_master_sha"]},
            )
    step = {
        "attempted": bool(prior.get("attempted")),
        "verified": True,
        "observed_sha": verified["github_master_sha"],
        **({"recovered_by_readback": True} if recovered else {}),
    }
    for key in ("from_sha", "to_sha"):
        if key in prior:
            step[key] = prior[key]
    ctx.steps["base_sync"] = step
    ctx.persist(steps=ctx.steps)
    return verified


def run_mirror_pr(
    adapter: Any,
    *,
    op_id: str,
    mode: str = MODE_DRAFT,
    squash: bool = False,
    state_dir: str | Path | None = None,
    base_branch: str = DEFAULT_BASE_BRANCH,
    plan_only: bool = False,
) -> tuple[dict[str, Any], int]:
    """Mirror one GitHub PR to a GitLab MR with durable resume and mandatory checks."""

    _validate_arguments(op_id, mode, squash, base_branch)
    if plan_only:
        return _plan_only(adapter, op_id=op_id, mode=mode, squash=squash,
                          base_branch=base_branch)

    store = StateStore(state_directory(state_dir))
    state: dict[str, Any] = {"steps": {}, "checks": {}, "pr": None, "mr": None,
                             "plan": None, "resumed": False}
    ctx: MirrorContext | None = None
    try:
        with store.operation_lock(op_id):
            initial = store.get_operation(op_id)
            pr = normalize_pr(adapter.read_pr())
            state["pr"] = pr
            if pr["target_branch"] != base_branch:
                raise TGitError("mirror-pr-target-branch-invalid",
                                f"PR target branch must be the canonical base '{base_branch}'",
                                exit_code=EXIT_INVALID,
                                details={"target_branch": pr["target_branch"],
                                         "base_branch": base_branch})
            raw_adapter_binding = getattr(adapter, "binding", None)
            if raw_adapter_binding is None:
                adapter_binding: dict[str, Any] = {}
            elif not isinstance(raw_adapter_binding, dict):
                raise TGitError("mirror-pr-adapter-binding-invalid",
                                "Adapter binding must be an object",
                                exit_code=EXIT_INVALID)
            else:
                adapter_binding = dict(raw_adapter_binding)
            binding_value = binding(pr, mode=mode, squash=squash,
                                    base_branch=base_branch,
                                    adapter_binding=adapter_binding)
            request_digest = digest(binding_value)
            state["resumed"] = bool(initial)
            if initial and (initial.get("command") != "mirror-pr"
                            or initial.get("request_digest") != request_digest):
                raise TGitError("mirror-pr-operation-request-conflict",
                                "Operation ID belongs to another mirror-pr request",
                                exit_code=EXIT_CONFLICT)
            if initial and initial.get("status") == "completed" \
                    and isinstance(initial.get("result"), dict):
                cached = {**initial["result"], "cached": True, "resumed": True}
                return cached, int(cached.get("exit_code", EXIT_OK))

            ctx = MirrorContext(store, op_id, request_digest, binding_value,
                                initial, pr, mode, squash, base_branch)
            if not initial:
                ctx.persist(status="in_progress", mr_create_attempted=False)
            state = ctx.state
            plan = state.get("plan")

            # 1. Canonical base freshness: GitLab remote master -> GitHub mirror master.
            expected_base = plan.get("new_base_sha") if isinstance(plan, dict) else None
            fresh_base = _sync_or_verify_base(
                ctx, adapter, expected_base=expected_base)
            github_master = fresh_base["github_master_sha"]

            # 2. Prepare or reuse the isolated rebase/squash plan.
            plan = _prepare_plan(ctx, adapter, pr=pr, github_master=github_master,
                                 squash=squash)
            old_head = plan["old_head_sha"]
            new_head = plan["new_head_sha"]
            source_branch = pr["source_branch"]

            # 3/4. Publish both feature branches under exact leases and readback.
            sync_feature_branches(
                ctx, adapter, plan=plan, github_master=github_master,
                old_head=old_head, new_head=new_head, source_branch=source_branch)

            # 5-7. Draft MR, equivalence proof, then gated Ready/Draft transition.
            result, code = publish_mr(
                ctx, adapter, plan=plan, pr=pr, github_master=github_master,
                old_head=old_head, new_head=new_head, source_branch=source_branch)
            return result, code
    except TGitError as error:
        if ctx is not None:
            state = ctx.state
            state["steps"] = ctx.steps
            state["checks"] = ctx.checks
            attempted = ctx.unsettled_steps()
        else:
            attempted = error.exit_code == EXIT_UNKNOWN
        result = failure_result(state, error, op_id=op_id, mode=mode,
                                attempted=attempted)
        result["steps"] = state.get("steps") or {}
        if ctx is not None:
            try:
                status = "unknown" if result["outcome"] == "unknown" else "blocked"
                store.upsert_operation(op_id, {
                    "status": status, "result": result,
                    "command": "mirror-pr", "request_digest": ctx.request_digest,
                    "binding": ctx.binding, "steps": state.get("steps") or {},
                    "checks": state.get("checks") or {},
                })
            except Exception:
                pass
        return result, result["exit_code"]
    except Exception as error:  # adapter/transport failure is never a raw traceback
        attempted = ctx.unsettled_steps() if ctx is not None else False
        wrapped = TGitError(
            "mirror-pr-adapter-error",
            f"mirror-pr adapter operation did not complete: {type(error).__name__}",
            exit_code=EXIT_UNKNOWN if attempted else EXIT_BLOCKED,
        )
        if ctx is not None:
            state = ctx.state
            state["steps"] = ctx.steps
            state["checks"] = ctx.checks
        result = failure_result(state, wrapped, op_id=op_id, mode=mode,
                                attempted=attempted)
        if ctx is not None:
            try:
                store.upsert_operation(op_id, {
                    "status": result["outcome"], "result": result,
                    "command": "mirror-pr",
                    "request_digest": ctx.request_digest,
                    "binding": ctx.binding,
                    "steps": state.get("steps") or {},
                    "checks": state.get("checks") or {},
                })
            except Exception:
                pass
        return result, result["exit_code"]


__all__ = ["run_mirror_pr", "SCHEMA"]
