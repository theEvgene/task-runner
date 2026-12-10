"""Artifact proof must match its actual selected parents and deltas."""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.pair_contract import PairError
from t_git.stack_proof import verify_prepared


class GitObjects:
    def __init__(self):
        self.objects = {"base": {"tree": "base-tree", "parents": []},
                        "one": {"tree": "one-tree", "parents": ["base"]},
                        "two": {"tree": "two-tree", "parents": ["one"]},
                        "new-base": {"tree": "new-base-tree", "parents": ["base"]},
                        "new-one": {"tree": "new-one-tree", "parents": ["new-base"]},
                        "new-two": {"tree": "new-two-tree", "parents": ["new-one"]},
                        "squashed": {"tree": "two-tree", "parents": ["base"], "message": b"squash"}}
        self.deltas = {("base", "one"): "first", ("one", "two"): "second",
                       ("new-base", "new-one"): "first", ("new-one", "new-two"): "second"}

    def commit(self, sha):
        return self.objects[sha]

    def linear(self, base, head):
        chain = []
        while head != base:
            chain.insert(0, head)
            head, = self.objects[head]["parents"]
        return chain

    def delta_digest(self, base, head):
        return self.deltas[base, head]


class StackProofTests(unittest.TestCase):
    def setUp(self):
        self.git = GitObjects()
        self.node = {"ref": "refs/heads/feature", "parent_ref": "refs/heads/main",
                     "head_sha": "two", "parent_sha": "base"}
        self.request = {"repo": "/repo", "base": {"ref": "refs/heads/main", "sha": "new-base"},
                        "branches": [self.node], "rewrite": {"kind": "rebase", "refs": [self.node["ref"]]}}
        self.update = {"ref": self.node["ref"], "prepared_ref": self.node["ref"], "parent_ref": self.node["parent_ref"],
                       "expected_old_sha": "two", "old_base_sha": "base", "new_base_sha": "new-base",
                       "new_sha": "new-two", "tree_before": "two-tree", "tree_after": "new-two-tree",
                       "tree_unchanged": False, "changed": True, "proof": {"replayed": [
                           {"old_sha": "one", "new_sha": "new-one", "parent_sha": "new-base", "delta_sha256": "first"},
                           {"old_sha": "two", "new_sha": "new-two", "parent_sha": "new-one", "delta_sha256": "second"}]}}
        self.manifest = {"source_repo": self.request["repo"], "base": self.request["base"],
                         "source_branches": self.request["branches"], "rewrite_kind": "rebase", "updates": [self.update]}

    def test_valid_replay_and_actual_delta_mismatch(self):
        verify_prepared(self.manifest, self.request, self.git)
        self.git.deltas["new-one", "new-two"] = "wrong"
        with self.assertRaisesRegex(PairError, "stack_artifact_delta_mismatch"):
            verify_prepared(self.manifest, self.request, self.git)

    def test_missing_replay_or_wrong_parent_refuse(self):
        self.update["proof"]["replayed"].pop()
        with self.assertRaisesRegex(PairError, "stack_artifact_replay_count"):
            verify_prepared(self.manifest, self.request, self.git)
        self.update["parent_ref"] = "refs/heads/other"
        with self.assertRaisesRegex(PairError, "stack_artifact_parent_mismatch"):
            verify_prepared(self.manifest, self.request, self.git)

    def test_squash_selected_range_exact_tree_parent_and_message(self):
        self.request["rewrite"] = {"kind": "squash", "ref": self.node["ref"], "commits": ["one", "two"],
                                   "parent_sha": "base", "message": "squash"}
        self.manifest["rewrite_kind"] = "squash"
        self.update.update(new_base_sha="base", new_sha="squashed", tree_after="two-tree", tree_unchanged=True,
                           proof={"replayed": [], "squashed_commits": ["one", "two"], "squash_sha": "squashed",
                                  "squash_parent_sha": "base", "squash_tree_sha": "two-tree"})
        verify_prepared(self.manifest, self.request, self.git)
        self.git.objects["squashed"]["message"] = b"other"
        with self.assertRaisesRegex(PairError, "stack_artifact_squash_proof"):
            verify_prepared(self.manifest, self.request, self.git)

    def test_manifest_request_mismatch_refuses(self):
        bad = copy.deepcopy(self.manifest)
        bad["source_branches"][0]["head_sha"] = "one"
        with self.assertRaisesRegex(PairError, "stack_artifact_request_mismatch"):
            verify_prepared(bad, self.request, self.git)


if __name__ == "__main__":
    unittest.main()
