"""Production adapter for mirror-pr over existing t-git and t-gitlab primitives.

Configuration is validated completely before any runner call; every provider
read and write is fail-closed and re-bound to the canonical base model.
"""

from __future__ import annotations

import hashlib
import json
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
from .pair_contract import digest
from .proc import Runner, last_json_object
from .readers import read_github_pr, verify_github_repo
from .mirror_pr_identity import MirrorPrIdentityMixin, _SHA, _fail
from .readers_gitlab import read_gitlab_mr
from .stack_git import Git

SCRIPTS = Path(__file__).resolve().parents[1]


class MirrorPrAdapter(MirrorPrTransportMixin, MirrorPrIdentityMixin):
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
        if self._mr_url is not None:
            self._mr_url = self._mr_identity(self._mr_url)["url"]
        self._check_inputs()

    def _check_inputs(self) -> None:
        c = self.config
        try:
            current_route = resolve_route(c)
            route_digest = digest(current_route["bridge_route"])
        except TGitError as error:
            raise TGitError("mirror-pr-input-changed",
                            "Declared LAN route changed during the operation",
                            exit_code=EXIT_CONFLICT) from error
        if (sha256_file(self.path) != self.binding.get("config_sha256")
                or sha256_file(c["mapping_file"]) != self.binding.get("mapping_sha256")
                or sha256_file(c["bridge_config"]) != self.binding.get("bridge_config_sha256")
                or route_digest != self.binding.get("route_sha256")):
            raise TGitError("mirror-pr-input-changed",
                            "Config, mapping, bridge config or route changed during the operation",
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
        expected = self._mr_identity(mr_url)["url"]

        def guarded_runner(argv: Sequence[str]) -> tuple[int, str, str]:
            code, out, err = self.runner(argv)
            parts = [str(part) for part in argv]
            if (len(parts) > 2 and parts[1].replace("\\", "/").endswith("/t-gitlab.py")
                    and parts[2] in ("overview", "diff")):
                payload = last_json_object(out)
                if isinstance(payload, dict):
                    command = parts[2]
                    payload_url = payload.get("mr_url")
                    if not isinstance(payload_url, str):
                        _fail("mirror-pr-mr-identity-mismatch",
                              f"GitLab {command} returned no MR identity",
                              exit_code=EXIT_CONFLICT, expected_url=expected)
                    observed_url = self._mr_identity(payload_url)["url"]
                    if observed_url != expected:
                        _fail("mirror-pr-mr-identity-mismatch",
                              f"GitLab {command} returned a different MR identity",
                              exit_code=EXIT_CONFLICT, expected_url=expected,
                              observed_url=observed_url)
                    if command == "overview":
                        overview_mr = payload.get("mr")
                        if not isinstance(overview_mr, dict):
                            _fail("mirror-pr-mr-identity-mismatch",
                                  "GitLab overview returned no MR metadata",
                                  exit_code=EXIT_CONFLICT, expected_url=expected)
                        if overview_mr.get("iid") != self._mr_identity(expected)["iid"]:
                            _fail("mirror-pr-mr-identity-mismatch",
                                  "GitLab overview returned a different MR IID",
                                  exit_code=EXIT_CONFLICT, expected_url=expected,
                                  observed_iid=overview_mr.get("iid"))
            return code, out, err

        return read_gitlab_mr(expected, guarded_runner, scripts_dir=SCRIPTS,
                              common=self._gitlab_args(), repo=self.repo)

    def _child_op_id(self, source_branch: str, target_branch: str) -> str:
        raw = f"{self.config['github_pr_url']}:{source_branch}:{target_branch}"
        return "mirror-pr-mr-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def find_gitlab_mr(self, source_branch: str,
                       target_branch: str) -> dict[str, Any] | None:
        self._check_inputs()
        ident_url = self._mr_url
        if ident_url is not None:
            ident_url = self._mr_identity(ident_url)["url"]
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
            ident_url = self._mr_identity(mr["url"])["url"]
        observed = self._validate_observed_mr(
            self._read_gitlab(ident_url), expected_url=ident_url,
            source_branch=source_branch, target_branch=target_branch)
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
        ident = self._mr_identity(mr["url"])
        returned_url = payload.get("mr_url")
        if not isinstance(returned_url, str) \
                or self._mr_identity(returned_url)["url"] != ident["url"]:
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR payload identifies a different MR",
                  exit_code=EXIT_CONFLICT, expected_url=ident["url"],
                  observed_url=returned_url)
        if mr.get("iid") != ident["iid"]:
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR payload has a different MR IID",
                  exit_code=EXIT_CONFLICT, expected_iid=ident["iid"],
                  observed_iid=mr.get("iid"))
        if (mr.get("source_branch") != source_branch
                or mr.get("target_branch") != target_branch):
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR branches do not match the operation",
                  exit_code=EXIT_CONFLICT, url=ident["url"])
        mr_sha = str(mr.get("sha") or "").lower()
        if not _SHA.fullmatch(mr_sha) or mr_sha != expected_sha.lower():
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR head SHA does not match the published commit",
                  exit_code=EXIT_CONFLICT, url=ident["url"],
                  expected_sha=expected_sha, observed_sha=mr_sha)
        if bool(mr.get("draft")) is not bool(draft):
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR draft state does not match the request",
                  exit_code=EXIT_CONFLICT, url=ident["url"])
        state = mr.get("state")
        if state is not None and str(state).lower() != "opened":
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR is not open", exit_code=EXIT_CONFLICT,
                  url=ident["url"], state=state)
        observed = self._validate_observed_mr(
            self._read_gitlab(ident["url"]), expected_url=ident["url"],
            source_branch=source_branch, target_branch=target_branch)
        if str(observed.get("headSha") or "").lower() != expected_sha.lower():
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR readback head SHA does not match the published commit",
                  exit_code=EXIT_CONFLICT, url=ident["url"],
                  expected_sha=expected_sha, observed_sha=observed.get("headSha"))
        if bool(observed.get("draft")) is not bool(draft):
            _fail("mirror-pr-mr-identity-mismatch",
                  "Created MR readback draft state does not match the request",
                  exit_code=EXIT_CONFLICT, url=ident["url"])
        self._mr_url = observed["identity"]["url"]
        return self._mr_from_observation(observed)

    def set_gitlab_mr_draft(self, url: str, *, draft: bool) -> None:
        self._check_inputs()
        ident = self._mr_identity(url)
        canonical = ident["url"]
        flag = "--draft" if draft else "--ready"
        code, payload = self._gitlab_call("set-draft", ["--url", canonical, flag])
        mr = payload.get("mr") if isinstance(payload.get("mr"), dict) else None
        if code != 0 or payload.get("ok") is not True or not isinstance(mr, dict) \
                or bool(mr.get("draft")) is not draft:
            _fail("mirror-pr-write-unknown", "GitLab set-draft outcome is unknown",
                  draft=draft)
        returned_url = payload.get("mr_url")
        if not isinstance(returned_url, str) \
                or self._mr_identity(returned_url)["url"] != canonical:
            _fail("mirror-pr-write-unknown",
                  "GitLab set-draft returned a different MR identity",
                  draft=draft)
        snapshot_url = mr.get("url")
        if not isinstance(snapshot_url, str) \
                or self._mr_identity(snapshot_url)["url"] != canonical:
            _fail("mirror-pr-write-unknown",
                  "GitLab set-draft snapshot identifies a different MR",
                  draft=draft)
        if mr.get("iid") != ident["iid"]:
            _fail("mirror-pr-write-unknown",
                  "GitLab set-draft snapshot has a different MR IID",
                  draft=draft)
        if str(mr.get("state") or "").lower() != "opened":
            _fail("mirror-pr-write-unknown",
                  "GitLab set-draft snapshot is not an open MR", draft=draft)
        snapshot_sha = mr.get("sha")
        if not isinstance(snapshot_sha, str) \
                or not _SHA.fullmatch(snapshot_sha.lower()):
            _fail("mirror-pr-write-unknown",
                  "GitLab set-draft snapshot has no exact head SHA", draft=draft)
        for field in ("source_branch", "target_branch"):
            value = mr.get(field)
            if not isinstance(value, str) or not value:
                _fail("mirror-pr-write-unknown",
                      "GitLab set-draft snapshot has invalid branch identity",
                      draft=draft, field=field)
        self._mr_url = canonical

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
        mr_ident = self._mr_identity(mr.get("url") if isinstance(mr, dict) else None)
        canonical_mr_url = mr_ident["url"]
        gl_raw = self._validate_observed_mr(
            self._read_gitlab(canonical_mr_url), expected_url=canonical_mr_url,
            source_branch=pr["source_branch"], target_branch=pr["target_branch"])
        code, overview = self._gitlab_call("overview", ["--url", canonical_mr_url])
        if code not in (0, 6) or not isinstance(overview.get("mr"), dict):
            _fail("mirror-pr-gitlab-overview-unavailable",
                  "GitLab overview is unavailable")
        overview_url = overview.get("mr_url")
        if not isinstance(overview_url, str) \
                or self._mr_identity(overview_url)["url"] != canonical_mr_url:
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview returned a different MR identity",
                  exit_code=EXIT_CONFLICT, expected_url=canonical_mr_url,
                  observed_url=overview_url)
        gl_mr = overview["mr"]
        if gl_mr.get("iid") != mr_ident["iid"]:
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview returned a different MR IID",
                  exit_code=EXIT_CONFLICT, expected_iid=mr_ident["iid"],
                  observed_iid=gl_mr.get("iid"))
        if (gl_mr.get("source_branch") != pr["source_branch"]
                or gl_mr.get("target_branch") != pr["target_branch"]):
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview branches do not match the MR identity",
                  exit_code=EXIT_CONFLICT, url=canonical_mr_url)
        if str(gl_mr.get("state") or "").lower() != "opened":
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview MR is not open", exit_code=EXIT_CONFLICT,
                  url=canonical_mr_url, state=gl_mr.get("state"))
        if str(gl_mr.get("sha") or "").lower() != str(gl_raw.get("headSha") or "").lower():
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview head SHA differs from the MR readback",
                  exit_code=EXIT_CONFLICT, url=canonical_mr_url,
                  expected_sha=gl_raw.get("headSha"), observed_sha=gl_mr.get("sha"))
        if bool(gl_mr.get("draft")) != bool(gl_raw.get("draft")):
            _fail("mirror-pr-mr-identity-mismatch",
                  "GitLab overview draft state differs from the MR readback",
                  exit_code=EXIT_CONFLICT, url=canonical_mr_url)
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
