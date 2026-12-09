"""Shared real-repository fixture for the stack publication tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import stack
from t_git.pair_contract import digest
from t_git.stack_pair_plan import publication_plan


class Fixture:
    """One real source repo plus a real verified preparation artifact."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "source"
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                         "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                         "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
        self.git("init", "--quiet", "-b", "main")
        self.main = self.commit("base", "base")
        self.git("checkout", "--quiet", "-b", "a")
        self.a1 = self.commit("a1", "a1")
        self.a_tip = self.commit("a2", "a2")
        self.git("checkout", "--quiet", "-b", "b")
        self.b_tip = self.commit("b1", "b1")
        self.config = {
            "schema": "t-git-stack-config/1", "repo": str(self.repo),
            "base": {"ref": "refs/heads/main", "sha": self.main},
            "branches": [
                {"ref": "refs/heads/a", "head_sha": self.a_tip,
                 "parent_ref": "refs/heads/main", "parent_sha": self.main},
                {"ref": "refs/heads/b", "head_sha": self.b_tip,
                 "parent_ref": "refs/heads/a", "parent_sha": self.a_tip},
            ],
            "rewrite": {"kind": "squash", "ref": "refs/heads/a",
                        "commits": [self.a1, self.a_tip], "parent_sha": self.main,
                        "message": "Squash the first layer",
                        "descendants": ["refs/heads/b"]},
        }
        prepared = stack.prepare(self.config, root / "artifact")
        self.manifest = prepared["artifact"]
        self.digest = prepared["artifact_sha256"]
        self.plan_source = {"repo": self.manifest["source_repo"], "base": self.manifest["base"],
                            "branches": stack.inspect(self.config)["branches"]}
    def git(self, *args):
        proc = subprocess.run(
            ["git", "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
             "-C", str(self.repo), *args],
            env=self.env, capture_output=True, check=True, text=True, encoding="utf-8")
        return proc.stdout.strip()

    def commit(self, name, content):
        (self.repo / name).write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        self.git("commit", "--quiet", "-m", name)
        return self.git("rev-parse", "HEAD")

    def linked(self, leases):
        pairs = []
        for ref, (old, target) in leases.items():
            node = next(item for item in self.plan_source["branches"] if item["ref"] == ref)
            row = {"state": "open", "source_branch": ref.split("/")[-1],
                   "target_branch": node["parent_ref"].split("/")[-1],
                   "head_sha": node["head_sha"], "source_sha": old, "target_sha": target,
                   "url": f"https://example.invalid/{ref}"}
            pairs.append({"ref": ref, "parent_ref": node["parent_ref"],
                          "snapshot": {"github": dict(row), "gitlab": dict(row)}})
        evidence = {"base": self.plan_source["base"], "pairs": pairs}
        return {**evidence, "pair_evidence_sha256": digest(evidence)}

    def plan(self, leases=None):
        leases = leases or {"refs/heads/a": (self.a_tip, self.main),
                            "refs/heads/b": (self.b_tip, self.a_tip)}
        info = stack.inspect(self.config)
        return publication_plan(info, self.manifest, self.linked(leases), self.digest)
