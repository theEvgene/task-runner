"""Exact anchored net-change evidence, using real local Git objects."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.pair_history import history_assessment


class LocalGit:
    def __init__(self, path):
        self.path = path

    def run(self, *args, allowed=(0,)):
        result = subprocess.run(["git", "-C", str(self.path), *args],
                                capture_output=True, check=False)
        if result.returncode not in allowed:
            raise AssertionError((args, result.stderr))
        return result

    def sha(self):
        return self.run("rev-parse", "HEAD").stdout.decode().strip()

    def ancestor(self, old, new):
        return self.run("merge-base", "--is-ancestor", old, new, allowed=(0, 1)).returncode == 0

    def tree(self, sha):
        return self.run("rev-parse", f"{sha}^{{tree}}").stdout.decode().strip()

    def commit(self, payload, message):
        (self.path / "file").write_bytes(payload)
        self.run("add", "file")
        self.run("commit", "-qm", message)
        return self.sha()


class PairHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.git = LocalGit(Path(temp.name))
        self.git.run("init", "-q", "-b", "main")
        self.git.run("config", "user.name", "fixture")
        self.git.run("config", "user.email", "fixture@example.invalid")
        self.base = self.git.commit(b"base\n", "base")
        self.first = self.git.commit(b"intermediate\n", "first")
        self.tip = self.git.commit(b"new\n", "second")
        self.git.run("checkout", "-qb", "squash", self.base)
        self.squash = self.git.commit(b"new\n", "squash")

    def assess(self, src, dst, source_base=None, destination_base=None):
        return history_assessment(self.git,
            {"head_sha": src, "target_sha": source_base or self.base},
            {"head_sha": dst, "target_sha": destination_base or self.base})

    def test_equal_and_ancestry_in_both_directions(self):
        for source, destination, relation in ((self.tip, self.tip, "equal"),
                (self.tip, self.first, "fast-forward"),
                (self.first, self.tip, "reverse-fast-forward")):
            with self.subTest(relation=relation):
                observed, evidence = self.assess(source, destination)
                self.assertEqual(observed, relation)
                self.assertEqual(evidence["patch_equivalence"], "not-needed")

    def test_squash_equivalence_is_not_ancestry(self):
        for source, destination in ((self.tip, self.squash), (self.squash, self.tip)):
            with self.subTest(source=source):
                relation, evidence = self.assess(source, destination)
                self.assertEqual(relation, "patch-equivalent")
                self.assertEqual(evidence["patch_equivalence"], "proven")
                self.assertEqual(evidence["source_head_tree"], evidence["destination_head_tree"])
                self.assertFalse(self.git.ancestor(source, destination))
                self.assertFalse(self.git.ancestor(destination, source))

    def test_whitespace_changes_are_not_equivalent(self):
        changed = self.git.commit(b"new \n", "whitespace")
        relation, evidence = self.assess(self.tip, changed)
        self.assertEqual(relation, "diverged")
        self.assertEqual(evidence["patch_equivalence"], "not-equivalent")

    def test_unlike_base_trees_do_not_prove_equivalence(self):
        relation, evidence = self.assess(self.tip, self.squash, source_base=self.first)
        self.assertEqual(relation, "diverged")
        self.assertEqual(evidence["patch_equivalence"], "unavailable")

    def test_unanchored_tip_does_not_prove_equivalence(self):
        relation, evidence = self.assess(self.tip, self.squash, destination_base=self.first)
        self.assertEqual(relation, "diverged")
        self.assertFalse(evidence["destination_base_ancestor"])
        self.assertEqual(evidence["patch_equivalence"], "unavailable")


if __name__ == "__main__":
    unittest.main()
