"""Production adapter for mirror-pr over existing t-git and t-gitlab primitives.

Configuration is validated completely before any runner call; every provider
read and write is fail-closed and re-bound to the canonical base model.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_UNKNOWN, TGitError
from .github_source import GitHubSource
from .mirror_pr_adapter_sync import MirrorPrTransportMixin
from .mirror_pr_config import (SCHEMA, build_adapter, load_config, resolve_pr_url,
                               resolve_route, sha256_file)
from .mirror_pr_git import read_change_set
from .proc import Runner, last_json_object
from .readers import read_github_pr, verify_github_repo
from .readers_gitlab import read_gitlab_mr
from .stack_git import Git

SCRIPTS = Path(__file__).resolve().parents[1]
_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _fail(code: str, message: str, *, exit_code: int = EXIT_UNKNOWN,
          **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


class MirrorPrAdapter(MirrorPrTransportMixin):
    """Narrow, fail-closed production adapter bound to one config and PR."""

    def __init__(self, path: str, config: dict[str, Any], binding: dict[str, str],
                 runner: Runner) -> None:
        self.path, self.config, self.binding, self.runner = path, config, binding, runner
        self.repo = Path(config["repo"]).resolve()
        self.base_branch = config["base_branch"]
        self.github_url = f"https://{config['github_host']}/{config['github_repo']}.git"
        self.api = GitHubSource({"host": config["github_host"],
                                 "repo": config["github_repo"]}, runner)
        self.route = resolve_route(config)
        self._mr_url: str | None = config.get("gitlab_mr_url")
        self._check_inputs()

    def _check_inputs(self) -> None:
        c = self.config
        if (sha256_file(self.path) != self.binding["config_sha256"]
                or sha256_file(c["mapping_file"]) != self.binding["mapping_sha256"]):
            raise TGitError("mirror-pr-input-changed",
                            "Config or mapping changed during the operation",
                            exit_code=EXIT_CONFLICT)

    def _git(self, repo: Path, *args: str, allowed: tuple[int, ...] = (0,),
             exit_code: int = EXIT_BLOCKED) -> str:
        try:
            code, out, err = self.runner(["git", "-C", str(repo), *args])
        except OSError as error:
            raise TGitError("mirror-pr-git-unavailable", "git could not start",
                            exit_code=EXIT_UNKNOWN) from error
        if code not in allowed:
            raise TGitError("mirror-pr-git-refused", f"git {args[0]} was refused",
                            exit_code=exit_code,
                            details={"operation": args[0], "git_exit": code,
                                     "detail": (err or out).strip()[:200]})
        return out

    def _ls_remote(self, remote: str, branch: str) -> str | None:
        out = self._git(self.repo, "ls-remote", "--heads", remote,
                        f"refs/heads/{branch}", exit_code=EXIT_UNKNOWN)
        rows = [line.split("\t", 1) for line in out.splitlines() if "\t" in line]
        rows = [(sha.strip().lower(), ref.strip()) for sha, ref in rows]
        rows = [row for row in rows if row[1] == f"refs/heads/{branch}"]
        if not rows:
            return None
        if len(rows) != 1 or not _SHA.fullmatch(rows[0][0]):
            _fail("mirror-pr-remote-ref-invalid",
                  "Remote branch observation is ambiguous", branch=branch)
        return rows[0][0]

    def _gh_fetch(self, *refs: str) -> None:
        if not refs:
            return
        self._git(self.repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                  "--", self.github_url, *refs, exit_code=EXIT_BLOCKED)

    def _ensure_commit(self, sha: str) -> None:
        code, _, _ = self.runner(["git", "-C", str(self.repo), "cat-file", "-e",
                                  f"{sha}^{{commit}}"])
        if code != 0:
            _fail("mirror-pr-object-unavailable",
                  "Required commit object is unavailable locally", exit_code=EXIT_BLOCKED,
                  sha=sha)

    def _gitlab_args(self) -> list[str]:
        args = ["--mode", "bridge", "--target", self.config["bridge_target"],
                "--config", self.config["bridge_config"]]
        if self.config.get("gitlab_state_dir"):
            args += ["--state-dir", self.config["gitlab_state_dir"]]
        return args

    def _gitlab_call(self, command: str, extra: Sequence[str]) -> tuple[int, dict[str, Any]]:
        self._check_inputs()
        argv = [sys.executable, str(SCRIPTS / "t-gitlab.py"), command,
                *self._gitlab_args(), *extra]
        code, out, err = self.runner(argv)
        payload = last_json_object(out)
        if not isinstance(payload, dict):
            raise TGitError("mirror-pr-gitlab-result-unavailable",
                            "t-gitlab returned no JSON object", exit_code=EXIT_UNKNOWN,
                            details={"exit": code,
                                     "detail": (err or out).strip()[:200]})
        return code, payload

    def _read_gitlab(self, mr_url: str) -> dict[str, Any]:
        return read_gitlab_mr(mr_url, self.runner, scripts_dir=SCRIPTS,
                              common=self._gitlab_args(), repo=self.repo)

    def _child_op_id(self, source_branch: str, target_branch: str) -> str:
        raw = f"{self.config['github_pr_url']}:{source_branch}:{target_branch}"
        return "mirror-pr-mr-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def _mr_from_observation(self, mr: dict[str, Any]) -> dict[str, Any]:
        return {"url": mr["identity"]["url"],
                "draft": bool(mr["draft"]),
                "title": mr.get("title", ""),
                "source_branch": mr.get("sourceRef", ""),
                "target_branch": mr.get("targetRef", ""),
                "head_sha": mr.get("headSha", "")}

    def find_gitlab_mr(self, source_branch: str,
                       target_branch: str) -> dict[str, Any] | None:
        self._check_inputs()
        ident_url = self._mr_url
        if ident_url is None:
            child = self._child_op_id(source_branch, target_branch)
            code, payload = self._gitlab_call("resume", ["--op-id", child])
            if code != 0:
                error = payload.get("error") if isinstance(
                    payload.get("error"), dict) else {}
                if error.get("code") == "op_not_found":
                    return None
                _fail("mirror-pr-gitlab-mr-lookup-unavailable",
                      "GitLab MR lookup by operation ID failed",
                      child_exit=code, reason=error.get("code"))
            result = payload.get("result") if isinstance(
                payload.get("result"), dict) else payload
            mr = result.get("mr") if isinstance(result.get("mr"), dict) else None
            if mr is None or not isinstance(mr.get("url"), str):
                _fail("mirror-pr-gitlab-mr-lookup-unavailable",
                      "Completed create operation has no MR URL")
            ident_url = mr["url"]
        observed = self._read_gitlab(ident_url)
        if (observed.get("sourceRef") != source_branch
                or observed.get("targetRef") != target_branch
                or str(observed.get("state") or "").lower() != "opened"):
            _fail("mirror-pr-mr-identity-mismatch",
                  "Existing GitLab MR does not match source/target branches or is not open",
                  exit_code=EXIT_CONFLICT, url=ident_url)
        self._mr_url = observed["identity"]["url"]
        return self._mr_from_observation(observed)

    def create_gitlab_mr(self, *, source_branch: str, target_branch: str,
                         expected_sha: str, title: str, description: str,
                         draft: bool) -> dict[str, Any]:
        self._check_inputs()
        child = self._child_op_id(source_branch, target_branch)
        with tempfile.TemporaryDirectory(prefix="t-git-mirror-pr-mr-") as tmp:
            title_file = Path(tmp) / "title.txt"
            description_file = Path(tmp) / "description.txt"
            title_file.write_text(title or f"Mirror {source_branch}", encoding="utf-8")
            description_file.write_text(description or "", encoding="utf-8")
            extra = ["--op-id", child, "--host", self.config["_gitlab_host"],
                     "--project", self.config["_gitlab_project"],
                     "--source-branch", source_branch,
                     "--target-branch", target_branch,
                     "--expected-sha", expected_sha,
                     "--title-file", str(title_file),
                     "--description-file", str(description_file),
                     "--draft" if draft else "--ready"]
            code, payload = self._gitlab_call("create-mr", extra)
        mr = payload.get("mr") if isinstance(payload.get("mr"), dict) else None
        if code != 0 or payload.get("ok") is not True or mr is None \
                or not isinstance(mr.get("url"), str):
            _fail("mirror-pr-mr-create-failed", "GitLab create-mr did not return an MR",
                  gitlab_exit=code,
                  error_code=(payload.get("error") or {}).get("code"))
        self._mr_url = mr["url"]
        return {"url": mr["url"], "draft": bool(mr.get("draft")),
                "title": str(mr.get("title") or title),
                "source_branch": source_branch, "target_branch": target_branch,
                "head_sha": expected_sha}

    def set_gitlab_mr_draft(self, url: str, *, draft: bool) -> None:
        self._check_inputs()
        flag = "--draft" if draft else "--ready"
        code, payload = self._gitlab_call("set-draft", ["--url", url, flag])
        mr = payload.get("mr") if isinstance(payload.get("mr"), dict) else None
        if code != 0 or payload.get("ok") is not True or not isinstance(mr, dict) \
                or bool(mr.get("draft")) is not draft:
            _fail("mirror-pr-write-unknown", "GitLab set-draft outcome is unknown",
                  draft=draft)
        self._mr_url = url

    def _change_set_with_trees(self, base: str, head: str,
                               plan: dict[str, Any]) -> dict[str, Any]:
        for repo in (Path(plan["workspace"]), self.repo):
            if not repo.is_dir():
                continue
            try:
                git = Git(repo)
                git.commit(base)
                git.commit(head)
                change_set = read_change_set(git, base, head)
                return {"tree_sha": git.commit(head)["tree"],
                        "base_tree_sha": git.commit(base)["tree"],
                        "change_set": change_set}
            except TGitError:
                continue
        _fail("mirror-pr-object-unavailable",
              "Cannot prove provider tree/diff evidence from local objects",
              base=base, head=head)

    def observe_mirror(self, pr: dict[str, Any], mr: dict[str, Any],
                       *, plan: dict[str, Any]) -> dict[str, Any]:
        self._check_inputs()
        verify_github_repo(self.config["github_host"], self.config["github_repo"],
                           self.runner)
        gh_raw = read_github_pr(self.config["github_pr_url"], self.runner)
        gl_raw = self._read_gitlab(mr["url"])
        code, overview = self._gitlab_call("overview", ["--url", mr["url"]])
        if code not in (0, 6) or not isinstance(overview.get("mr"), dict):
            _fail("mirror-pr-gitlab-overview-unavailable",
                  "GitLab overview is unavailable")
        gl_mr = overview["mr"]
        gh_head, gh_base = gh_raw["headSha"], gh_raw["baseSha"]
        gl_head, gl_base = gl_raw["headSha"], gl_raw["baseSha"]
        if not all(_SHA.fullmatch(value or "") for value in
                   (gh_head, gh_base, gl_head, gl_base)):
            _fail("mirror-pr-observe-invalid", "Provider SHAs are incomplete")
        gh_git = self._change_set_with_trees(gh_base, gh_head, plan)
        gl_git = self._change_set_with_trees(gl_base, gl_head, plan)
        merge_state = str(gh_raw.get("mergeStateStatus") or "").upper()
        gh_row = {"head_sha": gh_head, "base_sha": gh_base,
                  "tree_sha": gh_git["tree_sha"],
                  "base_tree_sha": gh_git["base_tree_sha"],
                  "change_set": gh_git["change_set"], "ci": gh_raw.get("ci"),
                  "has_conflicts": merge_state in ("DIRTY", "CONFLICT")}
        gl_row = {"head_sha": gl_head, "base_sha": gl_base,
                  "tree_sha": gl_git["tree_sha"],
                  "base_tree_sha": gl_git["base_tree_sha"],
                  "change_set": gl_git["change_set"], "ci": gl_raw.get("ci"),
                  "conflicts": gl_mr.get("conflicts") or [],
                  "has_conflicts": gl_mr.get("has_conflicts"),
                  "merge_status": gl_mr.get("merge_status")
                  or gl_mr.get("detailed_merge_status")}
        self._check_inputs()
        return {"github": gh_row, "gitlab": gl_row}


__all__ = ["SCHEMA", "MirrorPrAdapter", "build_adapter", "load_config",
           "resolve_pr_url", "sha256_file"]
