"""Shared offline fixtures for mirror-pr orchestrator tests (no network)."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from t_git.errors import TGitError
from t_git.mirror_pr_git import prepare_rewrite


class RepoFixture:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "source repo"
        self.repo.mkdir()
        self.workspace_root = root / "scratch"
        self.workspace_root.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("GIT_")}
        self.env.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture Author",
            "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_AUTHOR_DATE": "1700000000 +0000",
            "GIT_COMMITTER_NAME": "Fixture Committer",
            "GIT_COMMITTER_EMAIL": "committer@example.invalid",
            "GIT_COMMITTER_DATE": "1700000000 +0000",
        })
        self.git("init", "--quiet", "-b", "master")
        self.old_base = self.commit("base.txt", "base\n", "base")
        self.git("checkout", "--quiet", "-b", "feature/topic")
        self.commit("feature-a.txt", "A\n", "add feature a")
        self.commit("feature-b.txt", "B\n", "add feature b")
        self.old_head = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "master")
        self.new_base = self.commit("mirror.txt", "fresh base\n", "advance master")
        self.git("checkout", "--quiet", "feature/topic")

    def git(self, *args: str, repo: Path | None = None) -> str:
        proc = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
             "-c", f"core.hooksPath={os.devnull}", "-C", str(repo or self.repo),
             *args],
            capture_output=True, env=self.env, check=True)
        return proc.stdout.decode("utf-8").strip()

    def commit(self, path: str, content: str, message: str) -> str:
        (self.repo / path).write_bytes(content.encode("utf-8"))
        self.git("add", "--", path)
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def advance_master(self, path: str = "later.txt", content: str = "later\n") -> str:
        self.git("checkout", "--quiet", "master")
        sha = self.commit(path, content, "advance master again")
        self.git("checkout", "--quiet", "feature/topic")
        return sha


class FakeAdapter:
    """In-memory provider adapter with real local Git rewrite planning."""

    def __init__(self, fixture: RepoFixture) -> None:
        self.fixture = fixture
        self.repo = fixture.repo
        self.workspace_root = fixture.workspace_root
        self.base_branch = "master"
        self.old_base = fixture.old_base
        self.old_head = fixture.old_head
        self.gitlab_master = fixture.new_base
        self.github_master = fixture.old_base
        self.github_branch = fixture.old_head
        self.gitlab_branch = None
        self.mr = None
        self.mr_draft = False
        self.pr_draft = False
        self.target_branch = "master"
        self.events: list[str] = []
        self.counts = {
            "observe_base": 0, "prepare": 0, "push_github": 0,
            "push_gitlab": 0, "create_mr": 0, "set_draft": 0,
            "observe_mirror": 0, "sync_base": 0,
        }
        self.set_drafts: list[tuple[str, bool]] = []
        self.plans: list[dict] = []
        self.workspaces: list[Path] = []
        self.ignore_sync = False
        self.fail_github_push_before = False
        self.fail_github_push_after = False
        self.fail_gitlab_push_before = False
        self.fail_mr_create_after = False
        self.after_prepare = None
        self.branch_reads: list[dict] = []
        self.gitlab_ci: dict | None = None
        self.github_ci: dict | None = None
        self.mirror_overrides: dict[str, dict] = {}

    def read_pr(self) -> dict:
        self.events.append("read_pr")
        url = "https://github.example/owner/app/pull/29"
        return {
            "identity": {"url": url, "number": 29, "host": "github.example",
                         "repo": "owner/app"},
            "url": url, "number": 29, "host": "github.example", "repo": "owner/app",
            "title": "Fixture PR", "body": "Fixture body", "state": "open",
            "source_branch": "feature/topic", "target_branch": self.target_branch,
            "head_sha": self.old_head, "base_sha": self.old_base,
            "merge_base_sha": self.old_base, "draft": self.pr_draft,
        }

    def observe_base(self) -> dict:
        self.events.append("observe_base")
        self.counts["observe_base"] += 1
        return {
            "github": {"branch": "master", "sha": self.github_master},
            "gitlab": {"branch": "master", "sha": self.gitlab_master},
        }

    def sync_github_base(self, *, expected_sha: str, observed_old_sha: str) -> None:
        self.events.append("sync_github_base")
        self.counts["sync_base"] += 1
        if self.ignore_sync:
            return
        if self.github_master != observed_old_sha:
            raise TGitError("mirror-pr-stale-base", "base drifted",
                            exit_code=4)
        self.github_master = expected_sha

    def prepare_feature(self, pr: dict, *, old_base_sha: str, new_base_sha: str,
                        squash: bool) -> dict:
        self.events.append("prepare_feature")
        self.counts["prepare"] += 1
        workspace = self.workspace_root / f"ws-{len(self.workspaces)}"
        self.workspaces.append(workspace)
        plan = prepare_rewrite(
            workspace, self.repo, old_base_sha=old_base_sha,
            new_base_sha=new_base_sha, old_head_sha=self.old_head,
            squash=squash)
        self.plans.append(plan)
        callback = self.after_prepare
        self.after_prepare = None
        if callback is not None:
            callback(self)
        return plan

    def observe_feature_branches(self, source_branch: str) -> dict:
        self.events.append("observe_feature_branches")
        if self.branch_reads:
            return self.branch_reads.pop(0)
        return {"github": self.github_branch, "gitlab": self.gitlab_branch}

    def push_github_feature(self, source_branch: str, old_head: str,
                            new_head: str, *, plan: dict) -> None:
        self.events.append("push_github_feature")
        self.counts["push_github"] += 1
        if self.github_branch != old_head:
            raise TGitError("mirror-pr-sha-drift", "lease changed", exit_code=4)
        if plan["new_head_sha"] != new_head:
            raise TGitError("mirror-pr-sha-drift", "plan mismatch", exit_code=4)
        if self.fail_github_push_before:
            self.fail_github_push_before = False
            raise RuntimeError("simulated GitHub push failure before write")
        self.github_branch = new_head
        if self.fail_github_push_after:
            self.fail_github_push_after = False
            raise RuntimeError("simulated GitHub push unknown outcome")

    def push_gitlab_feature(self, source_branch: str, *, old_sha: str | None,
                            new_sha: str, target_branch: str, plan: dict) -> None:
        self.events.append("push_gitlab_feature")
        self.counts["push_gitlab"] += 1
        if self.gitlab_branch != old_sha:
            raise TGitError("mirror-pr-sha-drift", "lease changed", exit_code=4)
        if target_branch != self.base_branch or plan["new_head_sha"] != new_sha:
            raise TGitError("mirror-pr-sha-drift", "plan mismatch", exit_code=4)
        if self.fail_gitlab_push_before:
            self.fail_gitlab_push_before = False
            raise RuntimeError("simulated GitLab push failure before write")
        self.gitlab_branch = new_sha

    def find_gitlab_mr(self, source_branch: str,
                       target_branch: str) -> dict | None:
        self.events.append("find_gitlab_mr")
        return dict(self.mr) if isinstance(self.mr, dict) else None

    def create_gitlab_mr(self, *, source_branch: str, target_branch: str,
                         expected_sha: str, title: str, description: str,
                         draft: bool) -> dict:
        self.events.append("create_gitlab_mr")
        self.counts["create_mr"] += 1
        url = ("https://gitlab.example/group/app/-/merge_requests/"
               f"{self.counts['create_mr']}")
        self.mr = {"url": url, "draft": bool(draft), "title": title,
                   "source_branch": source_branch,
                   "target_branch": target_branch,
                   "head_sha": expected_sha,
                   "base_sha": self.github_master}
        if self.fail_mr_create_after:
            self.fail_mr_create_after = False
            raise RuntimeError("simulated MR create unknown after success")
        return dict(self.mr)

    def observe_mirror(self, pr: dict, mr: dict, *, plan: dict) -> dict:
        self.events.append("observe_mirror")
        self.counts["observe_mirror"] += 1
        new_head = plan["new_head_sha"]
        new_base = plan["new_base_sha"]
        cs = plan["change_set_after"]
        change_set = {"base_sha": new_base, "head_sha": new_head,
                      "paths": list(cs["paths"]), "digest": cs["digest"]}
        gh_row = {
            "head_sha": new_head, "base_sha": new_base,
            "tree_sha": plan["new_tree_sha"],
            "base_tree_sha": plan["new_base_tree_sha"],
            "change_set": dict(change_set),
        }
        gl_row = {
            "head_sha": new_head, "base_sha": new_base,
            "tree_sha": plan["new_tree_sha"],
            "base_tree_sha": plan["new_base_tree_sha"],
            "change_set": dict(change_set),
            "conflicts": [], "has_conflicts": False,
            "merge_status": "can_be_merged",
        }
        if self.github_ci is not None:
            gh_row["ci"] = dict(self.github_ci)
        if self.gitlab_ci is not None:
            gl_row["ci"] = dict(self.gitlab_ci)
        for side, row in (("github", gh_row), ("gitlab", gl_row)):
            override = self.mirror_overrides.get(side)
            if override:
                row.update(override)
        return {"github": gh_row, "gitlab": gl_row}

    def set_gitlab_mr_draft(self, url: str, *, draft: bool) -> None:
        self.events.append("set_gitlab_mr_draft")
        self.counts["set_draft"] += 1
        self.set_drafts.append((url, bool(draft)))
        if not isinstance(self.mr, dict) or self.mr.get("url") != url:
            raise RuntimeError("MR URL mismatch")
        self.mr = {**self.mr, "draft": bool(draft)}


def make_temp_root() -> tuple[tempfile.TemporaryDirectory, Path]:
    temp = tempfile.TemporaryDirectory()
    return temp, Path(temp.name)
