"""Provider observation and publication mixin for the production mirror-pr adapter."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_UNKNOWN, TGitError
from .mirror_pr_git import prepare_rewrite
from .mirror_pr_source import signed_import_branch
from .pair_core import PairError, github_push_args
from .pair_rewrite import branch_delivery, owned_delivery
from .readers import read_github_pr, verify_github_repo
from .stack_git import Git

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\Z")


def _fail(code: str, message: str, *, exit_code: int = EXIT_UNKNOWN,
          **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


def _wrap_pair(error: Exception, *, exit_code: int) -> TGitError:
    code = str(getattr(error, "code", "") or "pair-error")
    return TGitError("mirror-pr-" + code.replace("_", "-"),
                     "The owned delivery/publication contract refused this step",
                     exit_code=exit_code, details={"reason": code})


class MirrorPrTransportMixin:
    """Reads/writes bound to the adapter's validated config and single PR."""

    def read_pr(self) -> dict[str, Any]:
        self._check_inputs()
        c = self.config
        verify_github_repo(c["github_host"], c["github_repo"], self.runner)
        raw = read_github_pr(c["github_pr_url"], self.runner)
        ident = raw["identity"]
        status, data = self.api.request(
            "GET", f"{self.api.prefix}/pulls/{ident['number']}")
        fields: list[str] = []
        if status != 200:
            fields.append("status")
        if data.get("html_url") != ident["url"]:
            fields.append("html_url")
        if data.get("number") != ident["number"]:
            fields.append("number")
        head_row = data.get("head") if isinstance(data.get("head"), dict) else {}
        head_repo = head_row.get("repo") if isinstance(head_row.get("repo"), dict) else {}
        if head_repo.get("full_name") != c["github_repo"]:
            fields.append("head.repo")
        if head_row.get("ref") != raw["sourceRef"]:
            fields.append("head.ref")
        if str(head_row.get("sha") or "").lower() != raw["headSha"].lower():
            fields.append("head.sha")
        if fields:
            _fail("mirror-pr-pr-unreadable", "GitHub PR metadata is unavailable",
                  exit_code=EXIT_CONFLICT, reason="metadata-mismatch", fields=fields)
        source, target = raw["sourceRef"], raw["targetRef"]
        head, base = raw["headSha"], raw["baseSha"]
        if not _BRANCH.fullmatch(source) or not _BRANCH.fullmatch(target):
            _fail("mirror-pr-pr-refs-invalid", "PR branches are invalid",
                  exit_code=EXIT_BLOCKED)
        self._gh_fetch(f"refs/heads/{source}", f"refs/heads/{target}")
        self._ensure_commit(head)
        self._ensure_commit(base)
        out = self._git(self.repo, "merge-base", head, base, exit_code=EXIT_CONFLICT)
        merge_base = out.strip().lower()
        if not _SHA.fullmatch(merge_base):
            _fail("mirror-pr-merge-base-unavailable", "PR merge-base could not be proven",
                  exit_code=EXIT_CONFLICT)
        self._check_inputs()
        return {
            "identity": ident,
            "url": ident["url"], "number": ident["number"],
            "host": ident["host"], "repo": ident["repo"],
            "title": raw["title"], "body": str(data.get("body") or ""),
            "state": str(raw["state"]).lower(),
            "source_branch": source, "target_branch": target,
            "head_sha": head, "base_sha": base, "merge_base_sha": merge_base,
            "draft": bool(raw.get("draft")),
        }

    def _signed_branch(self, branch: str, *, tip_only: bool = False) -> Any:
        return signed_import_branch(
            self.runner, config=self.config, route=self.route, repo=self.repo,
            host=self.config["_gitlab_host"],
            project=self.config["_gitlab_project"],
            remote=self.config["gitlab_remote"], branch=branch, tip_only=tip_only)

    def observe_base(self) -> dict[str, Any]:
        self._check_inputs()
        gh = self.api.ref_sha(self.base_branch)
        if gh is None or not _SHA.fullmatch(gh.lower()):
            _fail("mirror-pr-base-unavailable", "GitHub mirror base branch is absent",
                  branch=self.base_branch)
        with self._signed_branch(self.base_branch, tip_only=True) as imported:
            if imported is None:
                _fail("mirror-pr-base-unavailable",
                      "GitLab remote base branch is absent", branch=self.base_branch)
            gl = imported.tip.lower()
        if not _SHA.fullmatch(gl):
            _fail("mirror-pr-base-unavailable", "GitLab remote base branch is absent",
                  branch=self.base_branch)
        return {"github": {"branch": self.base_branch, "sha": gh.lower()},
                "gitlab": {"branch": self.base_branch, "sha": gl}}

    def _verify_push_destination(self, repo: Path, remote: str, *,
                                 injected_url: str | None) -> None:
        """Prove the sole effective push URL is the mapped GitHub mirror."""

        def refuse(reason: str) -> None:
            _fail("mirror-pr-push-destination-unproven",
                  "Effective Git push destination is not the mapped GitHub mirror",
                  exit_code=EXIT_CONFLICT, reason=reason, remote=remote)

        def query(args: list[str]) -> tuple[int, str]:
            argv = ["git", "-C", str(repo)]
            if injected_url is not None:
                argv += ["-c", f"remote.{remote}.url={injected_url}"]
            argv += args
            try:
                code, out, err = self.runner(argv)
            except OSError:
                refuse("git-unavailable")
                raise AssertionError("unreachable")
            return int(code), str(out or "")

        def values(out: str) -> list[str]:
            parts = out.split("\0")
            if parts and parts[-1] == "":
                parts.pop()
            return parts

        code, out = query(["config", "--null", "--get-all",
                           f"remote.{remote}.pushurl"])
        if code not in (0, 1):
            refuse("config-unavailable")
        if code == 0:
            candidates, source = values(out), "pushurl"
        else:
            code, out = query(["config", "--null", "--get-all",
                               f"remote.{remote}.url"])
            if code not in (0, 1):
                refuse("config-unavailable")
            if code == 1:
                refuse("url-unproven")
            candidates, source = values(out), "url"
        if len(candidates) != 1 or candidates[0] != self.github_url:
            refuse(f"{source}-unproven")
        code, out = query(["config", "--null", "--get-regexp",
                           r"^url\..*\.(insteadof|pushinsteadof)$"])
        if code == 0:
            for record in values(out):
                _, sep, value = record.partition("\n")
                if not sep:
                    refuse("redirect-rule-unreadable")
                if self.github_url.startswith(value):
                    refuse("url-redirect")
        elif code != 1:
            refuse("config-unavailable")

    def sync_github_base(self, *, expected_sha: str, observed_old_sha: str) -> None:
        self._check_inputs()
        current = self.api.ref_sha(self.base_branch)
        if current is None or current.lower() != observed_old_sha.lower():
            _fail("mirror-pr-stale-base", "GitHub mirror master drifted before sync",
                  exit_code=EXIT_CONFLICT, expected=observed_old_sha, observed=current)
        with self._signed_branch(self.base_branch) as imported:
            if imported is None:
                _fail("mirror-pr-base-unavailable",
                      "GitLab remote base branch is absent", branch=self.base_branch)
            if imported.tip.lower() != expected_sha.lower():
                _fail("mirror-pr-stale-base",
                      "GitLab base moved between observation and sync",
                      exit_code=EXIT_CONFLICT, expected=expected_sha,
                      observed=imported.tip)
            branch_ref = self._git(
                imported.repo, "rev-parse", "--verify",
                f"refs/heads/{self.base_branch}^{{commit}}", exit_code=EXIT_UNKNOWN
            ).strip().lower()
            if branch_ref != imported.tip.lower():
                _fail("mirror-pr-signed-route-unverified",
                      "Verified temporary GitLab copy no longer points at the imported tip",
                      exit_code=EXIT_BLOCKED, expected=imported.tip,
                      observed=branch_ref, branch=self.base_branch)
            self._git(
                self.repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--", str(imported.repo), f"refs/heads/{self.base_branch}",
                exit_code=EXIT_UNKNOWN)
            self._ensure_commit(expected_sha)
            self._ensure_commit(observed_old_sha)
        ff_code, _, _ = self.runner(
            ["git", "-C", str(self.repo), "merge-base", "--is-ancestor",
             observed_old_sha, expected_sha])
        if ff_code != 0:
            _fail("mirror-pr-base-non-fast-forward",
                  "GitHub mirror base diverged from GitLab canonical base; "
                  "refusing non-fast-forward update",
                  exit_code=EXIT_CONFLICT, expected=expected_sha,
                  observed=observed_old_sha)
        remote = "mirrorpr"
        self._verify_push_destination(self.repo, remote,
                                      injected_url=self.github_url)
        try:
            push_args = github_push_args(
                remote, self.base_branch, observed_old_sha, expected_sha)
        except PairError as error:
            raise _wrap_pair(error, exit_code=EXIT_BLOCKED) from error
        argv = ["git", "-C", str(self.repo),
                "-c", f"remote.{remote}.url={self.github_url}", *push_args]
        code, _, _ = self.runner(argv)
        if code != 0:
            _fail("mirror-pr-write-unknown", "GitHub base sync outcome is unknown",
                  expected=expected_sha)
        after = self.api.ref_sha(self.base_branch)
        if after is None or after.lower() != expected_sha.lower():
            _fail("mirror-pr-write-unverified", "GitHub base did not read back",
                  expected=expected_sha, observed=after)

    def prepare_feature(self, pr: dict[str, Any], *, old_base_sha: str,
                        new_base_sha: str, squash: bool) -> dict[str, Any]:
        self._check_inputs()
        self._gh_fetch(f"refs/heads/{pr['source_branch']}",
                       f"refs/heads/{pr['target_branch']}")
        for sha in (old_base_sha, new_base_sha, pr["head_sha"]):
            self._ensure_commit(sha)
        workspace = Path(tempfile.gettempdir()) / \
            f"t-git-mirror-pr-{uuid.uuid4().hex}"
        plan = prepare_rewrite(workspace, self.repo, old_base_sha=old_base_sha,
                               new_base_sha=new_base_sha,
                               old_head_sha=pr["head_sha"], squash=squash)
        self._check_inputs()
        return plan

    def observe_feature_branches(self, source_branch: str) -> dict[str, str | None]:
        self._check_inputs()
        gh = self.api.ref_sha(source_branch)
        with self._signed_branch(source_branch, tip_only=True) as imported:
            gl = imported.tip if imported is not None else None
        return {"github": gh.lower() if gh else None,
                "gitlab": gl.lower() if gl else None}

    def push_github_feature(self, source_branch: str, old_head: str,
                            new_head: str, *, plan: dict[str, Any]) -> None:
        self._check_inputs()
        workspace = Path(plan["workspace"])
        if not workspace.is_dir():
            _fail("mirror-pr-workspace-missing", "Prepared workspace is unavailable")
        git = Git(workspace)
        commit = git.commit(new_head)
        if commit["tree"] != plan["new_tree_sha"]:
            _fail("mirror-pr-tree-mismatch", "Prepared commit tree changed",
                  exit_code=EXIT_CONFLICT)
        verify_github_repo(self.config["github_host"], self.config["github_repo"],
                           self.runner)
        remote = "mirror"
        code, _ = git.run("remote", "get-url", remote, allowed=(0, 2))
        if code == 2:
            git.run("remote", "add", remote, self.github_url)
        self._verify_push_destination(workspace, remote, injected_url=None)
        try:
            push_args = github_push_args(remote, source_branch, old_head, new_head)
        except PairError as error:
            raise _wrap_pair(error, exit_code=EXIT_BLOCKED) from error
        argv = ["git", "-C", str(workspace), *push_args]
        code, _, _ = self.runner(argv)
        if code != 0:
            _fail("mirror-pr-write-unknown", "GitHub feature push outcome is unknown",
                  branch=source_branch)

    def _push_child(self, source_branch: str, target_branch: str,
                    new_sha: str) -> str:
        raw = (f"{self.config['github_pr_url']}:{source_branch}:"
               f"{target_branch}:{new_sha}")
        return "mirror-pr-push-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def push_gitlab_feature(self, source_branch: str, *, old_sha: str | None,
                            new_sha: str, target_branch: str,
                            plan: dict[str, Any]) -> None:
        from .deliver_config import validate_config
        from .deliver_steps import execute_branch

        self._check_inputs()
        workspace = Path(plan["workspace"])
        if not workspace.is_dir():
            _fail("mirror-pr-workspace-missing", "Prepared workspace is unavailable")
        if plan.get("new_tree_sha") != Git(workspace).commit(new_sha)["tree"]:
            _fail("mirror-pr-tree-mismatch", "Prepared commit tree changed",
                  exit_code=EXIT_CONFLICT)
        try:
            owned = owned_delivery(self.config, self.route, self.repo)
        except PairError as error:
            raise _wrap_pair(error, exit_code=EXIT_BLOCKED) from error
        rewrite = old_sha is not None
        if old_sha is None:
            # A brand-new GitLab feature branch is published through the
            # fast-forward branch route, which requires a checked-out branch
            # in the owned scratch worktree and no remote lease.
            Git(workspace).run("-c", "advice.detachedHead=false", "checkout",
                               "-B", source_branch, new_sha)
        body = {key: plan[key] for key in
                ("old_base_sha", "new_base_sha", "old_head_sha", "new_head_sha",
                 "new_tree_sha", "change_set_before", "change_set_after")}
        publication_plan_sha256 = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        artifact_sha256 = hashlib.sha256(
            json.dumps({**body, "workspace_tree": plan.get("new_tree_sha")},
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        action = {
            "expected_old_sha": old_sha,
            "desired_sha": new_sha, "worktree": str(workspace),
            "expected_target_sha": plan["new_base_sha"],
            "tree_sha": plan["new_tree_sha"],
            "artifact_sha256": artifact_sha256,
            "publication_plan_sha256": publication_plan_sha256,
        }
        before = {"gitlab": {"source_branch": source_branch,
                             "target_branch": target_branch,
                             "target_sha": plan["new_base_sha"]}}
        pair = {"gitlab": {"host": self.config["_gitlab_host"],
                           "project": self.config["_gitlab_project"]}}
        child = self._push_child(source_branch, target_branch, new_sha)
        try:
            raw_config = branch_delivery(
                self.route, pair, self.repo, owned, action, before, child, rewrite)
            config = validate_config(raw_config)
        except PairError as error:
            raise _wrap_pair(error, exit_code=EXIT_BLOCKED) from error
        result = execute_branch(
            config, self.runner,
            hashlib.sha256(child.encode("utf-8")).hexdigest()[:16])
        if result.get("published") is not True or result.get("exit") != 0:
            _fail("mirror-pr-write-unknown", "GitLab feature push outcome is unknown",
                  branch=source_branch)
