"""Existing native provider owners for the opt-in paired completion."""

from __future__ import annotations

from t_gitlab.pair_state import snapshot_digest

from . import retain_source
from .github_source import GitHubSource
from .pair_complete import gitlab_gate
from .pair_contract import PairError
from .readers import verify_github_repo


class CompletionAdapter:
    def __init__(self, base):
        self.base = base
        self.binding, self.git = base.binding, base.git

    def observe(self):
        return self.base.observe()

    def completion_gate(self, snapshot, destination):
        if destination == "gitlab":
            return gitlab_gate(snapshot, self.base.approval(snapshot))
        identity = self.base.pair["github"]
        self.base.check_inputs()
        verify_github_repo(identity["host"], identity["repo"], self.base.runner)
        api = GitHubSource(identity, self.base.runner)
        status, data = api.request("GET", f"{api.prefix}/pulls/{identity['number']}")
        head, base = data.get("head"), data.get("base")
        row = snapshot["github"]
        if (status != 200 or data.get("html_url") != row["url"] or data.get("number") != row["number"]
                or data.get("state") != "open" or data.get("merged") is not False
                or data.get("draft") is not False or not isinstance(head, dict) or not isinstance(base, dict)
                or head.get("sha") != row["head_sha"] or head.get("ref") != row["source_branch"]
                or base.get("sha") != row["target_sha"] or base.get("ref") != row["target_branch"]):
            return {"status": "blocked", "reason": "github_merge_snapshot_unproven", "codes": []}
        if data.get("mergeable") is not True or data.get("mergeable_state") != "clean":
            return {"status": "blocked", "reason": "github_native_merge_blocked", "codes": []}
        return {"status": "ready", "reason": "github_native_merge_ready", "codes": []}

    def retain_original(self, snapshot, child, store):
        gh, gl = snapshot["github"], snapshot["gitlab"]
        self.base.check_inputs()
        return retain_source.retain(
            {"schema": retain_source.SCHEMA, "github_pr": gh["url"], "gitlab_mr": gl["url"],
             "mapping_file": self.base.config["mapping_file"], "source_branch": gh["source_branch"],
             "expected_head_sha": gh["head_sha"], "authorize": ["restore-source"]},
            op_id=child, runner=self.base.runner, state_dir=str(store.dir))

    def submit_merge(self, action, snapshot, child, reserve):
        self.base.check_inputs()
        destination = action["destination"]
        row = snapshot[destination]
        if (row["state"] != "open" or row["head_sha"] != action["expected_head_sha"]
                or row["target_sha"] != action["expected_target_sha"]):
            raise PairError("pair_plan_stale")
        if destination == "gitlab":
            c = self.base.config
            reserve()
            code, result = self.base.gitlab("merge-mr", [
                "--expected-sha", row["head_sha"], "--pair-state-sha256", snapshot_digest(row),
                "--profile-file", c["profile_file"], "--profile-sha256", c["profile_sha256"],
                "--op-id", child, "--squash", "--keep-source-branch"])
            if result.get("op_id") != child:
                raise PairError("gitlab_merge_child_unproven", 3)
            return {"exit_code": code, "job_id": result.get("job_id"),
                    "outcome": "reported" if code == 0 and result.get("ok") is True else "unknown"}
        identity = self.base.pair["github"]
        api = GitHubSource(identity, self.base.runner)
        reserve()
        status, data = api.request("PUT", f"{api.prefix}/pulls/{identity['number']}/merge",
                                   {"sha": row["head_sha"], "merge_method": action["merge_method"]})
        return {"http_status": status, "outcome": "reported" if status == 200 and data.get("merged") is True else "unknown"}
