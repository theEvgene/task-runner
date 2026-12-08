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
                        child_operation_id, github_push_args, merge_assessment, sync)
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
                else {"authorize", "profile_file", "profile_sha256"})
    if (not isinstance(config, dict) or config.get("schema") != SCHEMA
            or not required <= set(config) or set(config) - required - optional
            or any(not isinstance(config[key], str) or not config[key] for key in required)):
        raise PairError("pair_config_invalid", 2)
    _branch(config["source_branch"])
    _branch(config["target_branch"])
    if not Path(config["repo"]).is_absolute() or not Path(config["repo"]).is_dir():
        raise PairError("pair_local_repo_required", 2)
    if command == "sync-pair" and config.get("direction") not in DIRECTIONS:
        raise PairError("pair_direction_required", 2)
    if command == "merge-pair" and config.get("authorize", []) not in ([], ["restore-source"]):
        raise PairError("pair_merge_authorization_invalid", 2)
    if command == "sync-pair" and config.get("authorize", []) not in ([], ["sync-source"]):
        raise PairError("pair_sync_authorization_invalid", 2)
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

    def gitlab(self, command, extra=()):
        self.check_inputs()
        code, stdout, _ = self.runner([sys.executable, str(SCRIPTS / "t-gitlab.py"), command,
                                      "--mode", "bridge", "--target", self.config["bridge_target"],
                                      "--config", self.config["bridge_config"], "--url", self.pair["gitlab"]["url"], *extra])
        self.check_inputs()
        result = last_json_object(stdout)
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

    def publish(self, action, before, op_id):
        self.check_inputs()
        if action["destination"] == "github":
            return self.push_github(action, before)
        return self.push_gitlab(action, before, op_id)

    def push_github(self, action, before):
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
        if not self.git.ancestor(old, new):
            raise PairError("pair_history_conflict")
        if self.observe() != before:
            raise PairError("pair_plan_stale")
        code, out, _ = self.runner(git + ["remote", "get-url", "--push", "--all", remote])
        if code != 0 or out.splitlines() != [expected_url]:
            raise PairError("github_push_destination_unproven")
        self.check_inputs()
        code, _, _ = self.runner(git + github_push_args(remote, branch, old, new))
        return {"outcome": "sent" if code == 0 else "unknown", "git_exit": code}

    def push_gitlab(self, action, before, op_id):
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
        if not self.git.ancestor(old, new):
            raise PairError("pair_history_conflict")
        identity, gl = self.pair["gitlab"], before["gitlab"]
        child = child_operation_id(op_id)
        if self.observe() != before:
            raise PairError("pair_plan_stale")
        # The existing branch publisher enforces target SHA, exact remote lease,
        # ancestry, ownership of the Lenovo worktree and same-operation journal.
        config = validate_config({**owned, "intent": "branch", "authorize": ["import", "push"],
                                  "worktree": str(self.repo), "branch": gl["source_branch"],
                                  "target_branch": gl["target_branch"], "host": identity["host"],
                                  "project": identity["project"], "base": gl["target_sha"], "commit": new,
                                  "selection": {"commit": new}, "expected_previous": old,
                                  "expected_remote_sha": old, "operation_id": child,
                                  "shared": self.route["shared_dell_dir"], "queue": self.route["queue_dir"],
                                  "key_file": self.route["key_file"], "key_format": self.route["key_format"],
                                  "lenovo_python": self.route["lenovo_python"],
                                  "lenovo_skill_dir": self.route["lenovo_checkout"]})
        result = execute_branch(config, self.runner, hashlib.sha256(child.encode("utf-8")).hexdigest()[:16])
        child_result = result.get("result") or {}
        return {"outcome": child_result.get("outcome", "unknown"), "child_op_id": child,
                "job_id": child_result.get("jobId")}

    def approval(self, snapshot):
        c = self.config
        if not c.get("profile_file") or c.get("profile_sha256") != _sha_file(c["profile_file"]):
            raise PairError("pair_profile_pin_required", 2)
        _, result = self.gitlab("remediation-overview", ["--expected-sha", snapshot["gitlab"]["head_sha"],
                               "--profile-file", c["profile_file"], "--profile-sha256", c["profile_sha256"]])
        return result


def _merge(adapter, op_id, plan_only, plan_sha256, store):
    def evaluate():
        snapshot = adapter.observe()
        gh, gl = snapshot["github"], snapshot["gitlab"]
        approval = adapter.approval(snapshot) if gh["state"] == "merged" and gl["state"] == "open" else None
        action = merge_assessment(snapshot, adapter.git, approval)
        plan = {"binding": adapter.binding, "snapshot": snapshot, "action": action}
        return plan

    def receipt(plan):
        action = plan["action"]
        verified = bool(action.get("verified"))
        return {"ok": verified, "exit_code": 0 if verified else 1,
                "outcome": "merged_verified" if verified else "blocked", "snapshot": plan["snapshot"],
                "action": action, "plan_sha256": digest(plan), "merge_completed": verified}

    if plan_only:
        return {**receipt(evaluate()), "planned": True, "mutation_attempted": False}
    if not isinstance(plan_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256):
        raise PairError("pair_plan_sha256_required", 2)
    request = digest({"binding": adapter.binding, "plan_sha256": plan_sha256})
    with store.operation_lock(op_id):
        old = store.get_operation(op_id)
        if old and (old.get("command") != "merge-pair" or old.get("request_digest") != request):
            raise PairError("operation_request_conflict")
        if old and old.get("status") == "completed":
            return {**old["result"], "cached": True}
        plan = evaluate()
        snapshot, action = plan["snapshot"], plan["action"]
        gh, gl = snapshot["github"], snapshot["gitlab"]
        output = receipt(plan)
        if not old:
            if output["plan_sha256"] != plan_sha256:
                raise PairError("pair_plan_stale")
            store.upsert_operation(op_id, {"command": "merge-pair", "request_digest": request,
                                           "snapshot": snapshot, "plan": plan, "status": "planned"})
        else:
            pinned = old["snapshot"]
            # Never change the reviewed original source identity on recovery.
            if (pinned["github"]["head_sha"] != gh["head_sha"]
                    or pinned["gitlab"]["head_sha"] != gl["head_sha"]):
                raise PairError("pair_plan_stale")
        if not action.get("restore_source"):
            output["mutation_attempted"] = bool((old or {}).get("child_op_id"))
            store.upsert_operation(op_id, {"status": "completed" if output["ok"] else "blocked", "result": output})
            return output
        if adapter.config.get("authorize") != ["restore-source"]:
            raise PairError("pair_restore_authorization_required", 2)
        if old and old.get("plan", {}).get("action") != action:
            raise PairError("pair_plan_stale")
        pinned = (old or {}).get("snapshot", snapshot)
        if pinned["gitlab"] != gl or {**pinned["github"], "source_sha": gh["source_sha"]} != gh:
            raise PairError("pair_plan_stale")
        if evaluate() != plan:
            raise PairError("pair_plan_stale")
        child = "pair-retain-" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]
        store.upsert_operation(op_id, {"status": "in_progress", "child_op_id": child})
        result, code = retain_source.retain({"schema": retain_source.SCHEMA, "github_pr": gh["url"],
                                            "gitlab_mr": gl["url"], "mapping_file": adapter.config["mapping_file"],
                                            "source_branch": gh["source_branch"], "expected_head_sha": gh["head_sha"],
                                            "authorize": ["restore-source"]}, op_id=child, runner=adapter.runner,
                                           state_dir=str(store.dir))
        output["source_retention"] = result
        output["child_op_id"] = child
        output["mutation_attempted"] = True
        output["exit_code"] = 1 if code == 0 else code
        fresh = adapter.observe()
        if code == 0 and fresh["github"]["source_sha"] != gh["head_sha"]:
            output["exit_code"] = 3
            output["outcome"] = "unknown"
        output["snapshot"] = fresh
        store.upsert_operation(op_id, {"status": "blocked", "result": output})
        return output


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
        else:
            result = _merge(adapter, op_id, plan_only, plan_sha256, store)
    except (PairError, EvidenceError, TGitlabError, TGitError) as error:
        code = getattr(error, "code", "pair_evidence_unavailable")
        result = {"ok": False, "exit_code": getattr(error, "exit_code", 3), "outcome": "blocked",
                  "error": {"code": code, "details": error.details if isinstance(error, PairError) else {}}}
    result.update(schema=SCHEMA, command=command, op_id=op_id)
    resume = {"config": config, "op_id": op_id, "state_dir": state_dir,
              "plan_sha256": plan_sha256 or result.get("plan_sha256")}
    reason = (result.get("error") or {}).get("code") or (result.get("action") or {}).get("reason") or result["outcome"]
    if result.get("planned") and (result["ok"] or (result.get("action") or {}).get("restore_source")):
        kind = "apply"
    else:
        kind = "resume" if result["exit_code"] == 3 else "input"
    if kind == "input" and not result["ok"]:
        snapshot = result.get("snapshot") or (result.get("error") or {}).get("details", {}).get("observed") or {}
        action = result.get("action") or {}
        result["input"] = {"reason_code": reason, "context": snapshot, "blockers": action.get("blockers", []),
                           "choices": (["obtain_required_approval", "inspect_source_name_conflict"]
                                       if reason == "required_approval_missing" else
                                       ["inspect_current_pair", "prepare_new_authorized_plan", "cancel"]),
                           "constraints": ["no overwrite or approval without proof", "never replay unknown mutation"],
                           "continuation": resume}
    result["next_actions"] = [] if result["ok"] and not result.get("planned") else [
        {"kind": kind, "command": f"t-git {command}", "reason": reason, "args": resume}]
    return result, result["exit_code"]
