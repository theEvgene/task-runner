"""Shared model, validation, and durable context for t-git mirror-pr."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import mirror_pr_checks as checks
from .errors import (EXIT_BLOCKED, EXIT_CONFLICT, EXIT_INVALID, EXIT_OK,
                     EXIT_UNKNOWN, TGitError, next_action)

SCHEMA = "t-git-mirror-pr/1"
PLAN_SCHEMA = "t-git-mirror-pr-plan/1"
MODE_DRAFT = "draft"
MODE_READY_IF_CLEAN = "ready-if-clean"
DEFAULT_BASE_BRANCH = "master"
_SHA = re.compile(r"[0-9a-f]{40}\Z")


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def opt_sha(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise TGitError("mirror-pr-sha-invalid", f"{field} requires an exact 40-hex SHA",
                        exit_code=EXIT_UNKNOWN, details={"field": field})
    return value


def req_sha(value: Any, field: str, code: str = "mirror-pr-sha-invalid") -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise TGitError(code, f"{field} requires an exact 40-hex SHA",
                        exit_code=EXIT_UNKNOWN, details={"field": field})
    return value


def normalize_pr(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TGitError("mirror-pr-pr-unreadable", "PR observation is not an object",
                        exit_code=EXIT_UNKNOWN)
    ident = raw.get("identity") if isinstance(raw.get("identity"), dict) else {}
    url = str(ident.get("url") or raw.get("url") or "").strip()
    if not url:
        raise TGitError("mirror-pr-pr-unreadable", "PR URL is unavailable",
                        exit_code=EXIT_UNKNOWN)
    source = raw.get("source_branch") or raw.get("sourceRef") or ""
    target = raw.get("target_branch") or raw.get("targetRef") or ""
    if not isinstance(source, str) or not source or not isinstance(target, str) or not target \
            or source == target:
        raise TGitError("mirror-pr-pr-refs-invalid", "PR source and target branches are invalid",
                        exit_code=EXIT_INVALID)
    state = str(raw.get("state") or "open").lower()
    if state not in ("open",):
        raise TGitError("mirror-pr-pr-not-open", "Only an open GitHub PR can be mirrored",
                        exit_code=EXIT_BLOCKED, details={"state": state})
    head = req_sha(raw.get("head_sha") or raw.get("headSha"), "head_sha")
    base = req_sha(raw.get("base_sha") or raw.get("baseSha"), "base_sha")
    merge_base = raw.get("merge_base_sha") or raw.get("mergeBaseSha") or base
    merge_base = req_sha(merge_base, "merge_base_sha")
    return {
        "url": url,
        "number": raw.get("number") if isinstance(raw.get("number"), int)
        else ident.get("number", raw.get("number")),
        "host": str(ident.get("host") or raw.get("host") or ""),
        "repo": str(ident.get("repo") or raw.get("repo") or ""),
        "title": str(raw.get("title") or ""),
        "body": str(raw.get("body") or raw.get("description") or ""),
        "source_branch": source,
        "target_branch": target,
        "head_sha": head,
        "base_sha": base,
        "merge_base_sha": merge_base,
        "state": state,
        "draft": bool(raw.get("draft", raw.get("isDraft", False))),
    }


def binding(pr: dict[str, Any], *, mode: str, squash: bool,
            base_branch: str,
            adapter_binding: dict[str, Any] | None = None) -> dict[str, Any]:
    value = {
        "pr_url": pr["url"],
        "pr_number": pr["number"],
        "source_branch": pr["source_branch"],
        "target_branch": pr["target_branch"],
        "base_branch": base_branch,
        "mode": mode,
        "squash": bool(squash),
    }
    if adapter_binding:
        value["adapter"] = adapter_binding
    return value


def normalize_plan(raw: Any, *, pr: dict[str, Any], old_base: str,
                   new_base: str, squash: bool) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TGitError("mirror-pr-plan-invalid", "Adapter returned no rewrite plan",
                        exit_code=EXIT_UNKNOWN)
    plan = dict(raw)
    plan.setdefault("old_base_sha", old_base)
    plan.setdefault("new_base_sha", new_base)
    plan.setdefault("old_head_sha", pr["head_sha"])
    plan.setdefault("squash", squash)
    for field in ("old_base_sha", "new_base_sha", "old_head_sha", "new_head_sha"):
        plan[field] = req_sha(plan.get(field), f"plan.{field}")
    if plan["old_base_sha"] != old_base:
        raise TGitError("mirror-pr-plan-stale", "Prepared plan old base differs from PR base",
                        exit_code=EXIT_CONFLICT,
                        details={"expected_old_base": old_base,
                                 "planned_old_base": plan["old_base_sha"]})
    if plan["new_base_sha"] != new_base:
        raise TGitError("mirror-pr-stale-base", "Prepared plan new base differs from mirror master",
                        exit_code=EXIT_CONFLICT,
                        details={"expected_new_base": new_base,
                                 "planned_new_base": plan["new_base_sha"]})
    if plan["old_head_sha"] != pr["head_sha"]:
        raise TGitError("mirror-pr-sha-drift", "Prepared plan old head differs from PR head",
                        exit_code=EXIT_CONFLICT,
                        details={"expected_old_head": pr["head_sha"],
                                 "planned_old_head": plan["old_head_sha"]})
    for key in ("change_set_before", "change_set_after"):
        if not isinstance(plan.get(key), dict):
            raise TGitError("mirror-pr-change-set-invalid",
                            f"Plan is missing {key}", exit_code=EXIT_UNKNOWN)
    return plan


def evaluate_plan(plan: dict[str, Any], *, squash: bool) -> dict[str, Any]:
    conflicts = plan.get("conflict_files") or plan.get("conflicts") or []
    if plan.get("conflict") or conflicts:
        raise TGitError(
            "mirror-pr-rebase-conflict",
            "The feature history conflicts or diverges from the fresh base",
            exit_code=EXIT_CONFLICT,
            hint="Diagnose base/history and resolve the PR branch before mirroring.",
            details={"conflict_files": conflicts, "old_base_sha": plan.get("old_base_sha"),
                     "new_base_sha": plan.get("new_base_sha")},
        )
    composition = checks.check_change_set_composition(
        before=plan["change_set_before"], after=plan["change_set_after"],
        label="feature-rewrite")
    gh = {"head_sha": plan["old_head_sha"], "tree_sha": plan.get("old_tree_sha"),
          "base_sha": plan.get("old_base_sha"),
          "base_tree_sha": plan.get("old_base_tree_sha"),
          "change_set": plan["change_set_before"]}
    gl = {"head_sha": plan["new_head_sha"], "tree_sha": plan.get("new_tree_sha"),
          "base_sha": plan.get("new_base_sha"),
          "base_tree_sha": plan.get("new_base_tree_sha"),
          "change_set": plan["change_set_after"]}
    equivalence = checks.check_content_equivalence(gh, gl)
    return {"composition": composition, "rewrite_equivalence": equivalence,
            "squash": bool(plan.get("squash", squash)), "conflicts": []}


def read_base(adapter: Any, base_branch: str, phase: str, *,
              expected_master_sha: str | None = None) -> dict[str, Any]:
    """Read fresh base SHAs without requiring them to match yet (pre-sync)."""

    raw = adapter.observe_base()
    if not isinstance(raw, dict):
        raise TGitError("mirror-pr-base-unavailable", "Base observation is unavailable",
                        exit_code=EXIT_UNKNOWN)
    gl = raw.get("gitlab") if isinstance(raw.get("gitlab"), dict) else {}
    gh = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    gl_branch = gl.get("branch", base_branch)
    gh_branch = gh.get("branch", base_branch)
    if gl_branch != base_branch or gh_branch != base_branch:
        raise TGitError("mirror-pr-base-branch-invalid",
                        "GitLab remote master and GitHub mirror master must share the base branch",
                        exit_code=EXIT_INVALID,
                        details={"base_branch": base_branch, "gitlab_branch": gl_branch,
                                 "github_branch": gh_branch})
    gitlab_sha = req_sha(gl.get("sha"), "gitlab master sha")
    github_sha = req_sha(gh.get("sha"), "github master sha")
    expected = opt_sha(expected_master_sha, "expected_master_sha")
    if expected is not None and gitlab_sha != expected:
        raise TGitError(
            "mirror-pr-stale-base",
            "GitLab remote master moved after the operation plan was recorded",
            exit_code=EXIT_CONFLICT,
            hint="Prepare a new operation with a fresh --op-id after confirming the base.",
            details={"reason": "gitlab-remote-master-moved", "phase": phase,
                     "branch": base_branch, "gitlab_master_sha": gitlab_sha,
                     "github_master_sha": github_sha, "expected_master_sha": expected},
        )
    return {
        "ok": True,
        "phase": phase,
        "branch": base_branch,
        "gitlab_master_sha": gitlab_sha,
        "github_master_sha": github_sha,
        "expected_master_sha": expected,
        "needs_sync": github_sha != gitlab_sha,
    }


def observe_base(adapter: Any, base_branch: str, phase: str, *,
                 expected_master_sha: str | None = None,
                 feature_base_sha: str | None = None) -> dict[str, Any]:
    raw = read_base(adapter, base_branch, phase,
                    expected_master_sha=expected_master_sha)
    return checks.verify_base_freshness(
        phase=phase, gitlab_master_sha=raw["gitlab_master_sha"],
        github_master_sha=raw["github_master_sha"],
        expected_master_sha=expected_master_sha, feature_base_sha=feature_base_sha,
        branch=base_branch)


def branches(adapter: Any, source_branch: str) -> dict[str, str | None]:
    raw = adapter.observe_feature_branches(source_branch)
    if not isinstance(raw, dict) or set(raw) - {"github", "gitlab"}:
        raise TGitError("mirror-pr-branch-observation-invalid",
                        "Feature branch observation is malformed", exit_code=EXIT_UNKNOWN)
    return {"github": opt_sha(raw.get("github"), "github feature branch"),
            "gitlab": opt_sha(raw.get("gitlab"), "gitlab feature branch")}


def failure_result(state: dict[str, Any], error: TGitError, *, op_id: str,
                   mode: str, attempted: bool) -> dict[str, Any]:
    pr = state.get("pr") if isinstance(state.get("pr"), dict) else {}
    resume = next_action(
        "resume", "t-git mirror-pr",
        "Re-read the same operation and continue from the durable journal; never repeat an unknown write",
        op_id=op_id, pr=pr.get("url"),
    )
    actions = list(error.next_actions or [])
    if attempted or error.exit_code == EXIT_UNKNOWN:
        if not any(item.get("kind") == "resume" for item in actions):
            actions.append(resume)
    mr = state.get("mr") if isinstance(state.get("mr"), dict) else None
    return {
        "schema": SCHEMA,
        "command": "mirror-pr",
        "op_id": op_id,
        "ok": False,
        "exit_code": EXIT_UNKNOWN if (attempted or error.exit_code == EXIT_UNKNOWN)
        else error.exit_code,
        "outcome": "unknown" if (attempted or error.exit_code == EXIT_UNKNOWN) else "blocked",
        "error": {"code": error.code, "message": error.message, "hint": error.hint,
                  "details": error.details},
        "mode": mode,
        "pr": state.get("pr"),
        "mr": mr,
        "links": {"github_pr": pr.get("url"),
                  "gitlab_mr": mr.get("url") if mr else None},
        "checks": state.get("checks") or {},
        "steps": state.get("steps") or {},
        "plan": state.get("plan"),
        "resumed": bool(state.get("resumed")),
        "cached": False,
        "next_actions": actions,
    }


class MirrorContext:
    """Mutable run state bound to one durable op-id journal record."""

    def __init__(self, store: Any, op_id: str, request_digest: str,
                 binding_value: dict[str, Any], initial: dict[str, Any] | None,
                 pr: dict[str, Any], mode: str, squash: bool,
                 base_branch: str) -> None:
        self.store = store
        self.op_id = op_id
        self.request_digest = request_digest
        self.binding = binding_value
        self.record = dict(initial or {})
        self.pr = pr
        self.mode = mode
        self.squash = squash
        self.base_branch = base_branch
        self.steps: dict[str, Any] = dict(self.record.get("steps") or {})
        self.checks: dict[str, Any] = dict(self.record.get("checks") or {})
        saved_mr = self.record.get("mr") if isinstance(self.record.get("mr"), dict) else None
        self.state: dict[str, Any] = {
            "steps": self.steps, "checks": self.checks, "pr": pr, "mr": saved_mr,
            "plan": self.record.get("plan") if isinstance(self.record.get("plan"), dict) else None,
            "resumed": bool(initial),
        }
        self.attempted_any = False

    def mark_attempted(self) -> None:
        self.attempted_any = True

    def persist(self, **fields: Any) -> None:
        self.record = {**self.record, **fields}
        self.record.setdefault("command", "mirror-pr")
        self.record["request_digest"] = self.request_digest
        self.record["binding"] = self.binding
        self.record["steps"] = self.steps
        self.record["checks"] = self.checks
        payload = {
            **fields,
            "command": "mirror-pr",
            "request_digest": self.request_digest,
            "binding": self.binding,
            "steps": self.steps,
            "checks": self.checks,
        }
        self.store.upsert_operation(self.op_id, payload)

    def unsettled_steps(self) -> bool:
        return any(
            isinstance(row, dict) and row.get("attempted") is True
            and row.get("verified") is not True
            for row in self.steps.values()
        )
