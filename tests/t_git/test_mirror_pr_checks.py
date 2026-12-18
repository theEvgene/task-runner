"""Offline contract tests for mirror-pr pure fail-closed checks."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.errors import TGitError
from t_git import mirror_pr_checks as checks

A = "a" * 40
B = "b" * 40
C = "c" * 40
D = "d" * 40
DG1 = "1" * 64
DG2 = "2" * 64


class MirrorPrChecksTests(unittest.TestCase):
    def assert_error(self, code, function, *args, **kwargs):
        with self.assertRaises(TGitError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, caught.exception.to_dict())
        return caught.exception

    def test_base_freshness_requires_equal_remote_and_mirror(self):
        ok = checks.verify_base_freshness(
            phase="plan", gitlab_master_sha=A, github_master_sha=A,
            expected_master_sha=A, feature_base_sha=A, branch="master")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["gitlab_master_sha"], A)

        error = self.assert_error(
            "mirror-pr-stale-base", checks.verify_base_freshness,
            phase="before-feature", gitlab_master_sha=A, github_master_sha=B)
        self.assertEqual(error.details["reason"], "github-mirror-master-mismatch")
        self.assertEqual(error.exit_code, 4)

        error = self.assert_error(
            "mirror-pr-stale-base", checks.verify_base_freshness,
            phase="resume", gitlab_master_sha=B, github_master_sha=B,
            expected_master_sha=A)
        self.assertEqual(error.details["reason"], "gitlab-remote-master-moved")

        error = self.assert_error(
            "mirror-pr-stale-base", checks.verify_base_freshness,
            phase="publish", gitlab_master_sha=A, github_master_sha=A,
            feature_base_sha=B)
        self.assertEqual(error.details["reason"], "feature-base-stale")

        self.assert_error(
            "mirror-pr-sha-invalid", checks.verify_base_freshness,
            phase="plan", gitlab_master_sha="bad", github_master_sha=A)

    def test_sha_drift_is_refused_before_write(self):
        ok = checks.check_sha_not_drifted(
            ref="github:feature", phase="before-push", expected=A, observed=A)
        self.assertTrue(ok["ok"])
        absent = checks.check_sha_not_drifted(
            ref="gitlab:feature", phase="before-push", expected=None,
            observed=None, allow_absent=True)
        self.assertIsNone(absent["observed"])

        error = self.assert_error(
            "mirror-pr-sha-drift", checks.check_sha_not_drifted,
            ref="github:feature", phase="before-write", expected=A, observed=B)
        self.assertEqual(error.exit_code, 4)
        self.assertEqual(error.details["expected"], A)
        self.assertEqual(error.details["observed"], B)
        self.assert_error(
            "mirror-pr-sha-drift", checks.check_sha_not_drifted,
            ref="github:feature", phase="before-write", expected=None,
            observed=A)
        self.assert_error(
            "mirror-pr-sha-invalid", checks.check_sha_not_drifted,
            ref="github:feature", phase="before-write", expected=A,
            observed="not-a-sha")

    def test_extraneous_and_missing_changes_are_detected(self):
        ok = checks.check_extraneous_changes(
            expected_paths=["a.txt", "b.txt"], observed_paths=["b.txt", "a.txt"],
            expected_digest=DG1, observed_digest=DG1)
        self.assertEqual(ok["paths"], ["a.txt", "b.txt"])

        error = self.assert_error(
            "mirror-pr-extraneous-change", checks.check_extraneous_changes,
            expected_paths=["a.txt"], observed_paths=["a.txt", "evil.txt"],
            expected_digest=DG1, observed_digest=DG1)
        self.assertEqual(error.details["extra_paths"], ["evil.txt"])

        error = self.assert_error(
            "mirror-pr-change-set-mismatch", checks.check_extraneous_changes,
            expected_paths=["a.txt", "b.txt"], observed_paths=["a.txt"],
            expected_digest=DG1, observed_digest=DG1)
        self.assertEqual(error.details["missing_paths"], ["b.txt"])

        self.assert_error(
            "mirror-pr-change-set-mismatch", checks.check_extraneous_changes,
            expected_paths=["a.txt"], observed_paths=["a.txt"],
            expected_digest=DG1, observed_digest=DG2)
        self.assert_error(
            "mirror-pr-change-set-mismatch", checks.check_extraneous_changes,
            expected_paths=["a.txt"], observed_paths=["a.txt"],
            expected_digest=DG1, observed_digest=None)

    def test_composition_relative_to_bases(self):
        before = {"base_sha": A, "head_sha": B, "paths": ["a.txt"], "digest": DG1}
        after = {"base_sha": C, "head_sha": D, "paths": ["a.txt"], "digest": DG1}
        result = checks.check_change_set_composition(before=before, after=after)
        self.assertTrue(result["ok"])
        self.assertEqual(result["before"]["base_sha"], A)
        self.assertEqual(result["after"]["base_sha"], C)

        self.assert_error(
            "mirror-pr-extraneous-change", checks.check_change_set_composition,
            before=before, after={**after, "paths": ["a.txt", "extra.txt"]})
        self.assert_error(
            "mirror-pr-change-set-mismatch", checks.check_change_set_composition,
            before=before, after={**after, "digest": DG2})
        self.assert_error(
            "mirror-pr-change-set-invalid", checks.check_change_set_composition,
            before={**before, "digest": None}, after=after)

    def test_equivalence_verdict_exact_tree_and_patch_paths(self):
        exact = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B, "tree_sha": C},
            {"head_sha": A, "base_sha": D, "tree_sha": D})
        self.assertTrue(exact["proven"])
        self.assertEqual(exact["verdict"], "exact")
        self.assertTrue(exact["headShaEqual"])

        tree = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B, "tree_sha": C, "base_tree_sha": D},
            {"head_sha": B, "base_sha": B, "tree_sha": C, "base_tree_sha": D})
        self.assertTrue(tree["proven"])
        self.assertEqual(tree["verdict"], "tree-equivalent")

        patch = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B, "change_set": {"paths": ["x"], "digest": DG1}},
            {"head_sha": C, "base_sha": D,
             "change_set": {"paths": ["x"], "digest": DG1}})
        self.assertTrue(patch["proven"])
        self.assertEqual(patch["verdict"], "patch-equivalent")

        divergent = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B, "change_set": {"paths": ["x"], "digest": DG1}},
            {"head_sha": C, "base_sha": B,
             "change_set": {"paths": ["x"], "digest": DG2}})
        self.assertFalse(divergent["proven"])
        self.assertEqual(divergent["verdict"], "divergent")

        tree_diff = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B, "tree_sha": C},
            {"head_sha": D, "base_sha": B, "tree_sha": D})
        self.assertFalse(tree_diff["proven"])
        self.assertEqual(tree_diff["verdict"], "divergent")

        unavailable = checks.equivalence_verdict(
            {"head_sha": A, "base_sha": B}, {"head_sha": C, "base_sha": B})
        self.assertFalse(unavailable["proven"])
        self.assertEqual(unavailable["verdict"], "unavailable")

        self.assert_error(
            "mirror-pr-equivalence-unavailable", checks.equivalence_verdict,
            {"head_sha": "bad"}, {"head_sha": C})
        self.assert_error(
            "mirror-pr-equivalence-unavailable", checks.check_content_equivalence,
            {"head_sha": A, "base_sha": B}, {"head_sha": C, "base_sha": B})
        self.assert_error(
            "mirror-pr-content-divergence", checks.check_content_equivalence,
            {"head_sha": A, "base_sha": B, "tree_sha": C},
            {"head_sha": D, "base_sha": B, "tree_sha": D})

    def test_ready_gate_blocks_unproven_and_unclean_states(self):
        proven = {"proven": True, "verdict": "patch-equivalent"}
        clean = checks.assess_ready(
            equivalence=proven, composition_ok=True, conflicts=[],
            pipeline={"state": "none", "complete": True, "pinned": True},
            github_ci={"state": "success"})
        self.assertTrue(clean["allowed"])
        self.assertEqual(clean["blockers"], [])
        checks.require_ready_transition(clean)

        for pipeline in (
            {"state": "none"},
            {"state": "none", "complete": True},
            {"state": "none", "pinned": True},
            {"state": "success", "complete": False, "pinned": True},
            {"state": "success", "complete": True, "pinned": False},
        ):
            with self.subTest(pipeline=pipeline):
                missing = checks.assess_ready(
                    equivalence=proven, composition_ok=True, conflicts=[],
                    pipeline=pipeline, github_ci={"state": "success"})
                self.assertFalse(missing["allowed"])
                self.assertIn("gitlab-pipeline-incomplete", missing["blockers"])

        blocked = checks.assess_ready(
            equivalence={"proven": False, "verdict": "unavailable"},
            composition_ok=False, conflicts=["conflict"],
            pipeline={"state": "running"}, github_ci={"state": "pending"})
        self.assertFalse(blocked["allowed"])
        self.assertEqual(set(blocked["blockers"]), {
            "content-equivalence-unproven", "change-set-composition-unclean",
            "merge-conflicts", "gitlab-pipeline-running", "github-checks-pending"})

        error = self.assert_error(
            "mirror-pr-draft-removal-forbidden", checks.require_ready_transition,
            blocked)
        self.assertEqual(error.exit_code, 1)
        self.assert_error(
            "mirror-pr-draft-removal-forbidden", checks.require_ready_transition,
            {"equivalence_proven": "yes"})


if __name__ == "__main__":
    unittest.main()
