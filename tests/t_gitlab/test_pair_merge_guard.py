"""The strict paired guard is opt-in and refuses stale readiness before PUT."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.models import TGitlabError
from t_gitlab.pair_merge_guard import pair_guard
from t_gitlab.pair_state import snapshot_digest


class PairMergeGuardTests(unittest.TestCase):
    def setUp(self):
        self.row = {"state": "open", "head_sha": "a" * 40, "target_sha": "b" * 40}
        self.params = {"url": "https://gitlab.example/team/app/-/merge_requests/12",
                       "expected_sha": self.row["head_sha"], "profile_file": "profile.json",
                       "profile_sha256": "c" * 64, "pair_state_sha256": snapshot_digest(self.row)}
        self.client = object()

    def test_ordinary_merge_has_no_implicit_guard(self):
        self.assertIsNone(pair_guard(self.client, {}))

    def test_paired_merge_requires_strict_profile(self):
        with self.assertRaises(TGitlabError) as error:
            pair_guard(self.client, {**self.params, "profile_file": None})
        self.assertEqual(error.exception.code, "pair_merge_pin_invalid")

    def test_guard_rechecks_gates_and_exact_snapshot(self):
        guard = pair_guard(self.client, self.params)
        with patch("t_gitlab.pair_merge_guard.assess_merge") as assess, \
                patch("t_gitlab.pair_merge_guard.observe") as observe:
            assess.return_value = ({}, [], {"approvals": {"approvers": ["reviewer"]}})
            observe.return_value = self.row
            guard()
            assess.assert_called_once_with(self.client, mr_url=self.params["url"],
                                           expected_sha=self.params["expected_sha"],
                                           profile_file=self.params["profile_file"],
                                           profile_sha256=self.params["profile_sha256"])
            observe.return_value = {**self.row, "target_sha": "d" * 40}
            with self.assertRaises(TGitlabError) as error:
                guard()
            self.assertEqual(error.exception.code, "pair_merge_snapshot_changed")
            self.assertFalse(error.exception.details["mutation_attempted"])

    def test_approval_or_gate_drift_stops_before_snapshot(self):
        guard = pair_guard(self.client, self.params)
        with patch("t_gitlab.pair_merge_guard.assess_merge") as assess, \
                patch("t_gitlab.pair_merge_guard.observe") as observe:
            for blockers, approvers in (([{"code": "head_drift"}], ["reviewer"]), ([], [])):
                assess.return_value = ({}, blockers, {"approvals": {"approvers": approvers}})
                with self.assertRaises(TGitlabError) as error:
                    guard()
                self.assertEqual(error.exception.code, "pair_merge_gates_changed")
                self.assertFalse(error.exception.details["mutation_attempted"])
            observe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
