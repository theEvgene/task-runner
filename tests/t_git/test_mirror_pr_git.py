"""Offline local Git planner tests for mirror-pr rebase/squash proofs."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.errors import TGitError
from t_git.mirror_pr_git import prepare_rewrite, read_change_set
from t_git.stack_git import Git


class MirrorPrGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "source repo"
        self.repo.mkdir()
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
        self.first = self.commit("feature-a.txt", "A\n", "add feature a")
        self.second = self.commit("feature-b.txt", "B\n", "add feature b")
        self.old_head = self.second
        self.git("checkout", "--quiet", "master")
        self.new_base = self.commit("mirror.txt", "fresh base\n", "advance master")
        self.git("checkout", "--quiet", "feature/topic")
        self.workspaces: list[Path] = []

    def tearDown(self) -> None:
        self.temp.cleanup()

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

    def workspace(self) -> Path:
        path = self.root / f"scratch-{len(self.workspaces)}"
        self.workspaces.append(path)
        return path

    def assert_error(self, code, function, *args, **kwargs):
        with self.assertRaises(TGitError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, caught.exception.to_dict())
        return caught.exception

    def test_pair_matches_exact_single_patch_bytes(self):
        git = Git(self.repo)
        text = self.commit("odd # [name].txt", self.first + "\r\n@@ marker\r\n", "text")
        binary = self.commit("asset.bin", "a\0b\r\n", "binary")
        self.git("commit", "--allow-empty", "-m", "empty")
        empty = self.git("rev-parse", "HEAD")
        for args in [(self.second, text, text, binary), (binary, empty, empty, empty),
                     (binary, empty, self.second, text)]:
            with patch.object(git, "_digest", side_effect=lambda raw: raw):
                expected = (git.delta_digest(*args[:2]), git.delta_digest(*args[2:]))
                with patch.object(git, "run", wraps=git.run) as run:
                    self.assertEqual(git.mirror_delta_pair(*args), expected)
                    self.assertEqual(run.call_count, 1)

    def test_ambiguous_pair_rechecks_both_deltas(self):
        git = Git(self.repo)
        args = (self.old_base, self.first, self.first, self.second)
        raw = f"{self.first}\n{self.second}\n{self.second}\n".encode()
        with patch.object(git, "run", side_effect=[(0, raw), (0, b"a"), (0, b"b")]) as run:
            self.assertEqual(git.mirror_delta_pair(*args), (git._digest(b"a"), git._digest(b"b")))
            self.assertEqual(run.call_count, 3)

    def test_pair_preserves_individual_output_limits(self):
        git = Git(self.repo)
        big = self.commit("large.txt", "x" * 1000000, "large")
        expected = git.delta_digest(self.second, big)
        with patch("t_git.stack_git.MAX_OUTPUT", 1500000):
            self.assertEqual(git.mirror_delta_pair(self.second, big, self.second, big),
                             (expected, expected))
        with patch("t_git.stack_git.MAX_OUTPUT", 500000):
            self.assert_error("stack-output-limit", git.mirror_delta_pair,
                              self.second, big, self.second, big)

    def test_rebase_onto_fresh_base_preserves_change_set_and_equivalence(self):
        plan = prepare_rewrite(
            self.workspace(), self.repo, old_base_sha=self.old_base,
            new_base_sha=self.new_base, old_head_sha=self.old_head,
            squash=False)
        self.assertFalse(plan["squash"])
        self.assertEqual(plan["old_base_sha"], self.old_base)
        self.assertEqual(plan["new_base_sha"], self.new_base)
        self.assertEqual(plan["old_head_sha"], self.old_head)
        self.assertNotEqual(plan["new_head_sha"], self.old_head)
        self.assertEqual(plan["replayed_count"], 2)
        self.assertEqual(len(plan["proofs"]), 2)
        self.assertEqual(plan["change_set_before"]["paths"],
                         ["feature-a.txt", "feature-b.txt"])
        self.assertEqual(plan["change_set_after"]["paths"],
                         plan["change_set_before"]["paths"])
        self.assertEqual(plan["change_set_after"]["digest"],
                         plan["change_set_before"]["digest"])
        self.assertTrue(plan["equivalence"]["proven"])
        self.assertEqual(plan["equivalence"]["verdict"], "patch-equivalent")
        self.assertFalse(plan["conflict"])
        self.assertEqual(
            self.git("rev-list", "--count", f"{self.new_base}..{plan['new_head_sha']}",
                     repo=Path(plan["workspace"])),
            "2")
        self.assertEqual(
            self.git("status", "--porcelain", repo=Path(plan["workspace"])), "")
        self.assertEqual(
            self.git("rev-parse", "HEAD", repo=Path(plan["workspace"])),
            plan["new_head_sha"])
        # Source repository and feature branch are untouched.
        self.assertEqual(self.git("rev-parse", "feature/topic"), self.old_head)
        self.assertEqual(self.git("rev-parse", "master"), self.new_base)

    def test_squash_onto_fresh_base_preserves_content_equivalence(self):
        plan = prepare_rewrite(
            self.workspace(), self.repo, old_base_sha=self.old_base,
            new_base_sha=self.new_base, old_head_sha=self.old_head, squash=True)
        self.assertTrue(plan["squash"])
        self.assertEqual(plan["replayed_count"], 0)
        self.assertEqual(plan["equivalence"]["verdict"], "patch-equivalent")
        self.assertTrue(plan["equivalence"]["proven"])
        self.assertEqual(plan["change_set_after"]["paths"],
                         plan["change_set_before"]["paths"])
        self.assertEqual(plan["change_set_after"]["digest"],
                         plan["change_set_before"]["digest"])
        prepared = Path(plan["workspace"])
        self.assertEqual(
            self.git("rev-list", "--count",
                     f"{self.new_base}..{plan['new_head_sha']}", repo=prepared),
            "1")
        self.assertEqual(
            self.git("rev-parse", f"{plan['new_head_sha']}^", repo=prepared),
            self.new_base)
        # Final trees: old tree plus the fresh base commit, and squashed tree
        # matches the replayed tree proven from the same change set.
        old_tree = self.git("rev-parse", f"{self.old_head}^{{tree}}")
        new_tree = self.git("rev-parse", f"{plan['new_head_sha']}^{{tree}}",
                            repo=prepared)
        self.assertNotEqual(old_tree, new_tree)
        self.assertEqual(new_tree, plan["new_tree_sha"])
        self.assertEqual(plan["equivalence"]["verdict"], "patch-equivalent")
        self.assertEqual(plan["equivalence"]["paths"],
                         ["feature-a.txt", "feature-b.txt"])
        # The squashed commit keeps the original final tree content plus fresh base.
        self.git("checkout", "--quiet", plan["new_head_sha"], repo=prepared)
        self.assertEqual((prepared / "feature-a.txt").read_text(encoding="utf-8"), "A\n")
        self.assertEqual((prepared / "feature-b.txt").read_text(encoding="utf-8"), "B\n")
        self.assertEqual((prepared / "mirror.txt").read_text(encoding="utf-8"),
                         "fresh base\n")

    def test_same_base_rebase_reparents_without_rewriting_content(self):
        plan = prepare_rewrite(
            self.workspace(), self.repo, old_base_sha=self.old_base,
            new_base_sha=self.old_base, old_head_sha=self.old_head,
            squash=False)
        self.assertEqual(plan["new_head_sha"], self.old_head)
        self.assertFalse(plan["prepared"])
        self.assertTrue(plan["equivalence"]["proven"])

    def test_history_divergence_and_missing_base_are_refused(self):
        self.git("checkout", "--quiet", "--orphan", "orphan")
        self.git("rm", "-rf", "--quiet", ".")
        orphan = self.commit("orphan.txt", "orphan\n", "orphan root")
        error = self.assert_error(
            "mirror-pr-history-divergence", prepare_rewrite,
            self.workspace(), self.repo, old_base_sha=self.old_base,
            new_base_sha=self.new_base, old_head_sha=orphan, squash=False)
        self.assertEqual(error.exit_code, 4)
        self.assert_error(
            "mirror-pr-object-unavailable", prepare_rewrite,
            self.workspace(), self.repo, old_base_sha=self.old_base,
            new_base_sha="f" * 40, old_head_sha=self.old_head)
        self.assert_error(
            "mirror-pr-history-divergence", prepare_rewrite,
            self.workspace(), self.repo, old_base_sha=self.new_base,
            new_base_sha=self.new_base, old_head_sha=self.old_head)

    def test_rebase_conflict_is_translated(self):
        self.git("checkout", "--quiet", "master")
        conflict_base = self.commit("feature-a.txt", "conflicting\n", "conflict base")
        plan_workspace = self.workspace()
        error = self.assert_error(
            "mirror-pr-rebase-conflict", prepare_rewrite,
            plan_workspace, self.repo, old_base_sha=self.old_base,
            new_base_sha=conflict_base, old_head_sha=self.old_head, squash=False)
        self.assertEqual(error.exit_code, 4)
        self.assertIn("conflict_files", error.details)

    def test_read_change_set_detects_extra_paths_and_bad_input(self):
        git = Git(self.repo)
        change = read_change_set(git, self.old_base, self.old_head)
        self.assertEqual(change["paths"], ["feature-a.txt", "feature-b.txt"])
        self.assertEqual(len(change["digest"]), 64)
        self.assert_error(
            "mirror-pr-object-unavailable", read_change_set, git,
            self.old_base, "e" * 40)
        self.assert_error(
            "mirror-pr-sha-invalid", read_change_set, git, "short", self.old_head)
        self.assert_error(
            "mirror-pr-workspace-invalid", prepare_rewrite, "relative/path",
            self.repo, old_base_sha=self.old_base, new_base_sha=self.new_base,
            old_head_sha=self.old_head)
        existing = self.workspace()
        existing.mkdir()
        self.assert_error(
            "mirror-pr-workspace-exists", prepare_rewrite, existing,
            self.repo, old_base_sha=self.old_base, new_base_sha=self.new_base,
            old_head_sha=self.old_head)


if __name__ == "__main__":
    unittest.main()
