"""Canonical t-git intent adapter for the paired provider evidence and leases."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

from t_gitlab.bridge_target import resolve_named_bridge_config
from t_gitlab.models import TGitlabError, validate_op_id
from t_gitlab.pair_state import EvidenceError, _branch, _sha, field_digests
from t_gitlab.state import StateStore

from . import retain_source
from .compare import validate_pair
from .errors import TGitError
from .github_source import GitHubSource
from .pair_core import (DIRECTIONS, GitEvidence, PairError, check_pair, digest,
                        child_operation_id, github_push_args, sync)
from .pair_merge import merge as _merge
from .pair_refusal import merge_refusal
from .pair_rewrite import branch_delivery, import_objects
from .proc import last_json_object
from .readers import verify_github_repo
from .stack_git import Git

SCHEMA = "t-git-pair/1"
SCRIPTS = Path(__file__).resolve().parents[1]


def _file(path):
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise PairError("pair_absolute_file_required", 2)
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise PairError("pair_file_unreadable", 2) from error
    if len(data) > 1024 * 1024:
        raise PairError("pair_file_too_large", 2)
    return data


def _sha_file(path):
    return hashlib.sha256(_file(path)).hexdigest()


def _config(path, command):
    try:
        config = json.loads(_file(path).decode("utf-8-sig"))
    except (UnicodeError, ValueError) as error:
        if isinstance(error, PairError):
            raise
        raise PairError("pair_config_invalid", 2) from error
    required = {"schema", "github_pr", "gitlab_mr", "mapping_file", "repo",
                "source_branch", "target_branch", "bridge_config", "bridge_target"}
    optional = ({"direction", "authorize", "github_remote", "delivery"} if command == "sync-pair"
                else {"authorize", "profile_file", "profile_sha256", "completion"})
    if command in ("stack-inspect", "stack-publish"):
        optional = {"authorize"}
    if (not isinstance(config, dict) or config.get("schema") != SCHEMA
            or not required <= set(config) or set(config) - required - optional
            or any(not isinstance(config[key], str) or not config[key] for key in required)):
        raise PairError("pair_config_invalid", 2)
    for field in ("source_branch", "target_branch"):
        try:
            _branch(config[field])
        except EvidenceError as error:
            raise PairError("pair_config_invalid", 2, field=field, reason="invalid_branch") from error
    if not Path(config["repo"]).is_absolute() or not Path(config["repo"]).is_dir():
        raise PairError("pair_local_repo_required", 2)
    if command == "sync-pair" and config.get("direction") not in DIRECTIONS:
        raise PairError("pair_direction_required", 2)
    if command == "merge-pair":
        completion = config.get("completion", False)
        allowed = ([], ["complete-merge"], ["complete-merge", "restore-source"]) if completion else ([], ["restore-source"])
        if type(completion) is not bool or config.get("authorize", []) not in allowed:
            raise PairError("pair_merge_authorization_invalid", 2)
    if command == "sync-pair" and config.get("authorize", []) not in ([], ["sync-source"]):
        raise PairError("pair_sync_authorization_invalid", 2)
    if command == "stack-inspect" and config.get("authorize", []) != []:
        raise PairError("stack_pair_read_only_authorization", 2)
    if command == "stack-publish" and config.get("authorize", []) != []:
        raise PairError("stack_pair_read_only_authorization", 2)
    return config


def github_snapshot(identity, runner):
    verify_github_repo(identity["host"], identity["repo"], runner)
    api = GitHubSource(identity, runner)
    endpoint = f"{api.prefix}/pulls/{identity['number']}"

    def read():
        status, data = api.request("GET", endpoint)
        if (status != 200 or data.get("html_url") != identity["url"]
                or type(data.get("number")) is not int or data["number"] != identity["number"]):
            raise PairError("github_pr_identity_unproven", 3)
        if data.get("state") == "open" and data.get("merged") is False:
            state = "open"
        elif data.get("state") == "closed" and data.get("merged") is True:
            state = "merged"
        else:
            raise PairError("github_pr_state_unsupported")
        head, base = data.get("head"), data.get("base")
        wanted = identity["repo"].lower()
        for side in (head, base):
            repo = side.get("repo") if isinstance(side, dict) else None
            if (not isinstance(repo, dict) or repo.get("private") is not True
                    or str(repo.get("full_name", "")).lower() != wanted
                    or str(repo.get("html_url", "")).lower() != f"https://{identity['host']}/{wanted}"):
                raise PairError("github_pr_repository_unproven")
        source, target = _branch(head.get("ref")), _branch(base.get("ref"))
        head_sha = _sha(head.get("sha"))
        source_sha, target_sha = api.ref_sha(source), api.ref_sha(target)
        if not target_sha or (state == "open" and (source_sha != head_sha or base.get("sha") != target_sha)):
            raise PairError("github_ref_drift")
        if "body" not in data:
            raise PairError("github_metadata_unavailable", 3)
        return {"url": identity["url"], "number": identity["number"], "project": identity["repo"],
                "state": state, "source_branch": source, "target_branch": target, "head_sha": head_sha,
                "source_sha": source_sha, "target_sha": target_sha,
                "merge_sha": _sha(data.get("merge_commit_sha")) if state == "merged" else None,
                **field_digests(data.get("title"), data["body"], data.get("draft"))}

    first, second = read(), read()
    if first != second:
        raise PairError("github_snapshot_changed")
    return second


class PairAdapter:
    def __init__(self, path, command, runner):
        self.path, self.command, self.runner = path, command, runner
        self.config_digest = _sha_file(path)
        self.config = _config(path, command)
        c = self.config
        self.mapping_digest = _sha_file(c["mapping_file"])
        self.pair = validate_pair(c["mapping_file"], c["gitlab_mr"], c["github_pr"])
        self.bridge_digest = _sha_file(c["bridge_config"])
        self.route = self._route()
        self.repo = Path(c["repo"]).resolve()
        self.local_git = Git(self.repo)
        self.git = GitEvidence(self.local_git)
        self.binding = {"schema": SCHEMA, "github_pr": self.pair["github"]["url"],
                        "gitlab_mr": self.pair["gitlab"]["url"],
                        "source_branch": c["source_branch"], "target_branch": c["target_branch"],
                        "direction": c.get("direction"), "authorize": c.get("authorize", []),
                        "config_sha256": self.config_digest, "mapping_sha256": self.mapping_digest,
                        "bridge_config_sha256": self.bridge_digest, "route_sha256": digest(self.route["bridge_route"])}
        self.check_inputs()

    def _route(self):
        return resolve_named_bridge_config(SimpleNamespace(config=self.config["bridge_config"],
                                                           target=self.config["bridge_target"]))

    def check_inputs(self):
        c = self.config
        if (_sha_file(self.path) != self.config_digest or _sha_file(c["mapping_file"]) != self.mapping_digest
                or _sha_file(c["bridge_config"]) != self.bridge_digest
                or self._route()["bridge_route"] != self.route["bridge_route"]
                or (c.get("profile_file") and _sha_file(c["profile_file"]) != c.get("profile_sha256"))):
            raise PairError("pair_input_changed")

    def gitlab(self, command, extra=(), *, refusal=None):
        self.check_inputs()
        code, stdout, _ = self.runner([sys.executable, str(SCRIPTS / "t-gitlab.py"), command,
                                      "--mode", "bridge", "--target", self.config["bridge_target"],
                                      "--config", self.config["bridge_config"], "--url", self.pair["gitlab"]["url"], *extra])
        self.check_inputs()
        result = last_json_object(stdout)
        if refusal is not None and merge_refusal(result, **refusal) is not None:
            # The owner's pre-submit refusal is a definitive not-started receipt,
            # not an unreadable provider: never collapse it into an unknown write.
            return code, result
        if not isinstance(result, dict) or result.get("mr_url") != self.pair["gitlab"]["url"]:
            raise PairError("gitlab_pair_read_unavailable", 3)
        return code, result

    def observe(self):
        self.check_inputs()
        github = github_snapshot(self.pair["github"], self.runner)
        code, result = self.gitlab("source-identity", ["--pair-state"])
        if code != 0 or result.get("schema") != "t-gitlab-pair-state/1" or result.get("ok") is not True:
            raise PairError("gitlab_pair_read_unavailable", 3)
        gitlab = result.get("snapshot")
        if (not isinstance(gitlab, dict) or gitlab.get("url") != self.pair["gitlab"]["url"]
                or gitlab.get("number") != self.pair["gitlab"]["iid"]
                or gitlab.get("project") != self.pair["gitlab"]["project"]):
            raise PairError("gitlab_pair_identity_unproven", 3)
        self.check_inputs()
        return check_pair({"github": github, "gitlab": gitlab}, source_branch=self.config["source_branch"],
                          target_branch=self.config["target_branch"])

    def publish(self, action, before, op_id, mark_attempted):
        self.check_inputs()
        if action["destination"] == "github":
            return self.push_github(action, before, mark_attempted)
        return self.push_gitlab(action, before, op_id, mark_attempted)

    def publish_rewrite(self, action, before, op_id, mark_attempted):
        """Publish one verified rewritten history under an exact old-SHA lease."""
        self.check_inputs()
        if action.get("rewrite_proved") is not True:
            raise PairError("stack_rewrite_unproved", 2)
        if action["destination"] == "github":
            return self.push_github(action, before, mark_attempted, rewrite=True)
        return self.push_gitlab(action, before, op_id, mark_attempted, rewrite=True)

    def push_github(self, action, before, mark_attempted, rewrite=False):
        remote = self.config.get("github_remote")
        if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", remote):
            raise PairError("github_remote_required", 2)
        identity = self.pair["github"]
        expected_url = f"https://{identity['host']}/{identity['repo']}.git"
        git = ["git", "-C", str(self.repo)]
        code, top, _ = self.runner(git + ["rev-parse", "--show-toplevel"])
        if code != 0 or Path(top.strip()).resolve() != self.repo:
            raise PairError("github_worktree_identity_unproven")
        code, out, _ = self.runner(git + ["remote", "get-url", "--push", "--all", remote])
        if code != 0 or out.splitlines() != [expected_url]:
            raise PairError("github_push_destination_unproven")
        verify_github_repo(identity["host"], identity["repo"], self.runner)
        branch = self.config["source_branch"]
        old, new = action["expected_old_sha"], action["desired_sha"]
        if not rewrite and not self.git.ancestor(old, new):
            raise PairError("pair_history_conflict")
        if rewrite:
            import_objects(self.repo, self.runner, action, branch, new)
        if self.observe() != before:
            raise PairError("pair_plan_stale")
        code, out, _ = self.runner(git + ["remote", "get-url", "--push", "--all", remote])
        if code != 0 or out.splitlines() != [expected_url]:
            raise PairError("github_push_destination_unproven")
        self.check_inputs()
        argv = git + github_push_args(remote, branch, old, new)
        mark_attempted()
        code, _, _ = self.runner(argv)
        return {"outcome": "sent" if code == 0 else "unknown", "git_exit": code}

    def push_gitlab(self, action, before, op_id, mark_attempted, rewrite=False):
        from .deliver_config import validate_config
        from .deliver_steps import execute_branch

        owned = self.config.get("delivery")
        required = {"lenovo_checkout", "lenovo_worktree", "receipt_dir", "dialect"}
        if (not isinstance(owned, dict) or set(owned) != required
                or any(not isinstance(owned[key], str) or not owned[key] for key in required)
                or not self.route.get("shared_dell_dir")):
            raise PairError("gitlab_owned_delivery_required", 2)
        receipt = Path(owned["receipt_dir"])
        shared = Path(self.route["shared_dell_dir"])
        if (not receipt.is_absolute() or receipt.resolve().is_relative_to(self.repo)
                or receipt.resolve().is_relative_to(shared.resolve())):
            raise PairError("pair_receipt_path_unproven", 2)
        old, new = action["expected_old_sha"], action["desired_sha"]
        if not rewrite and not self.git.ancestor(old, new):
            raise PairError("pair_history_conflict")
        child = child_operation_id(op_id)
        if self.observe() != before:
            raise PairError("pair_plan_stale")
        # The existing branch publisher enforces target SHA, exact remote lease,
        # ancestry, ownership of the Lenovo worktree and same-operation journal.
        config = validate_config(branch_delivery(self.route, self.pair, self.repo, owned,
                                                 action, before, child, rewrite))
        result = execute_branch(config, self.runner, hashlib.sha256(child.encode("utf-8")).hexdigest()[:16],
                                before_dispatch=lambda: mark_attempted("delegated"))
        child_result = result.get("result") or {}
        same_child = child_result.get("operationId") == child
        state = child_result.get("dispatchState")
        if (same_child and state == "not_started" and result.get("exit") == 1
                and child_result.get("outcome") == "refused"
                and "jobId" in child_result and child_result["jobId"] is None
                and child_result.get("candidates") == []
                and "resubmit" in child_result and child_result["resubmit"] is None
                and isinstance(child_result.get("reason"), str) and child_result["reason"]):
            mark_attempted("not_started")
            raise PairError(child_result["reason"], 1)
        if same_child and state == "attempted":
            mark_attempted()
        # Missing or ambiguous evidence deliberately leaves dispatch_pending
        # set: a driver crash may have followed publication.
        return {"outcome": child_result.get("outcome", "unknown"), "child_op_id": child,
                "job_id": child_result.get("jobId")}

    def approval(self, snapshot):
        c = self.config
        if not c.get("profile_file") or c.get("profile_sha256") != _sha_file(c["profile_file"]):
            raise PairError("pair_profile_pin_required", 2)
        _, result = self.gitlab("remediation-overview", ["--expected-sha", snapshot["gitlab"]["head_sha"],
                               "--profile-file", c["profile_file"], "--profile-sha256", c["profile_sha256"]])
        return result


def run_pair(command, *, config, op_id, state_dir, plan_sha256, plan_only, runner):
    state_dir = str(retain_source.state_directory(state_dir))
    try:
        if not plan_only and (not isinstance(op_id, str) or validate_op_id(op_id) != op_id):
            raise PairError("pair_op_id_required", 2)
        adapter = PairAdapter(config, command, runner)
        store = StateStore(Path(state_dir))
        if command == "sync-pair":
            result = sync(binding=adapter.binding, op_id=op_id, plan_sha256=plan_sha256, plan_only=plan_only,
                          observe=adapter.observe, git=adapter.git, publish=adapter.publish, store=store)
        elif adapter.config.get("completion") is True:
            from .pair_complete import complete
            from .pair_complete_io import CompletionAdapter
            result = complete(CompletionAdapter(adapter), op_id, plan_only, plan_sha256, store)
        else:
            result = _merge(adapter, op_id, plan_only, plan_sha256, store)
    except (PairError, EvidenceError, TGitlabError, TGitError) as error:
        code = getattr(error, "code", "pair_evidence_unavailable")
        result = {"ok": False, "exit_code": getattr(error, "exit_code", 3), "outcome": "blocked",
                  "error": {"code": code, "details": error.details if isinstance(error, PairError) else {}}}
    result.update(schema=SCHEMA, command=command, op_id=op_id)
    followup = {"config": config, "op_id": op_id, "state_dir": state_dir}
    pin = result.get("plan_sha256") if plan_only else plan_sha256 or result.get("plan_sha256")
    pinned = isinstance(pin, str) and re.fullmatch(r"[0-9a-f]{64}", pin) is not None
    args = {**followup, "plan_sha256": pin} if pinned else {**followup, "plan": True}
    action = result.get("action") or {}
    blockers = action.get("blockers", [])
    reason = ((result.get("error") or {}).get("code") or action.get("reason")
              or ("pair_history_unavailable" if action.get("relation") == "unavailable" else None)
              or (blockers[0] if blockers else None) or result["outcome"])
    required = None
    if result.get("planned") and (result["ok"] or action.get("restore_source")):
        if command == "sync-pair":
            required = ["sync-source"]
        elif action.get("candidate"):
            required = action["required_authorize"]
        elif action.get("restore_source"):
            required = ["restore-source"]
        if required and adapter.binding.get("authorize") != required:
            kind, reason = "input", "pair_authorization_required"
            args = {**followup, "plan": True}
        else:
            required = None
            kind = "apply" if pinned else "plan"
    elif (command == "sync-pair" and action.get("relation") == "unavailable"
          and result.get("mutation_attempted") is False):
        # Acquiring local Git evidence changes the plan; never apply its old pin.
        kind, args = "plan", {**followup, "plan": True}
    elif pinned and result.get("merge_not_started") is True:
        # A signed child proved its guarded merge never reached the PUT. The
        # reservation is released; resolve the live gates, then resume this
        # same operation with the original reviewed pin.
        kind, args = "resume", {**followup, "plan_sha256": pin}
    elif result["exit_code"] == 3:
        # Without a reviewed digest (or in read-only plan mode), retry
        # observation; never offer an apply-shaped resume with a null pin.
        kind = "resume" if pinned and not plan_only else "plan"
        if kind == "plan":
            args = {**followup, "plan": True}
    else:
        kind = "input"
        if command == "sync-pair" and blockers and result.get("mutation_attempted") is False:
            # Resolving a conflict changes the pinned state. Offer a new plan,
            # never an apply command for the rejected digest.
            args = {**followup, "plan": True}
    if kind == "input" and reason == "pair_plan_stale" and command == "merge-pair":
        args = {"config": config, "state_dir": state_dir, "plan": True}
    if kind == "input" and (not result["ok"] or required):
        snapshot = result.get("snapshot") or (result.get("error") or {}).get("details", {}).get("observed") or result.get("planned_snapshot") or {}
        result["input"] = {"reason_code": reason, "context": snapshot,
                           "blockers": (result.get("gate") or action.get("gate") or {}).get("codes", blockers),
                           "choices": (["authorize_and_replan", "cancel"] if required else
                                       ["obtain_required_approval", "inspect_source_name_conflict"]
                                       if reason == "required_approval_missing" else
                                       ["resolve_metadata_on_providers", "prepare_new_authorized_plan", "cancel"]
                                       if reason == "pair_metadata_conflict" else
                                       ["inspect_current_pair", "prepare_new_authorized_plan", "cancel"]),
                           "constraints": ["no overwrite or approval without proof", "never replay unknown mutation"],
                           "continuation": args}
        if required:
            result["input"].update(required_authorize=required, requires_new_plan=True)
        if command == "merge-pair" and reason == "pair_plan_stale":
            result["input"].update(requires_new_plan=True, requires_new_op_id=True)
        elif action.get("candidate") and not required:
            result["input"]["constraints"].append("resolve live gates, then resume with the original pin and op-id")
    result["next_actions"] = [] if result["ok"] and not result.get("planned") else [
        {"kind": kind, "command": f"t-git {command}", "reason": reason, "args": args}]
    return result, result["exit_code"]
