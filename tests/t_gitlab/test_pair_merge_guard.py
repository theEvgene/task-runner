"""The strict paired guard is opt-in and refuses stale readiness before PUT."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.bridge_stage import _parse_receipt_from_payload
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


class DevplatformPairedGuardTests(unittest.TestCase):
    """Corporate approvals (#205 DevPlatform) must gate the paired merge."""

    URL = "https://gitlab.tcsbank.ru/group/app/-/merge_requests/12"
    HEAD = "a" * 40
    PROJECT = "group%2Fapp"

    def setUp(self):
        self.snapshot = {"state": "open", "head_sha": self.HEAD, "target_sha": "b" * 40}
        self.params = {"url": self.URL, "expected_sha": self.HEAD, "profile_file": "profile.json",
                       "profile_sha256": "c" * 64, "pair_state_sha256": snapshot_digest(self.snapshot)}
        self.calls = []
        self.rules = [{"name": "peer", "approvals_required": 1, "approved": True}]
        self.mr = {"sha": self.HEAD, "state": "opened", "draft": False,
                   "detailed_merge_status": "mergeable", "has_conflicts": False}

    def client(self):
        calls, mr, rules = self.calls, self.mr, self.rules

        class Client:
            def get(self, host, path):
                calls.append((host, path))
                if path.endswith("/approval_state"):
                    return {"rules": rules}
                if path.endswith("/merge_requests/12"):
                    return dict(mr)
                raise AssertionError(path)

        return Client()

    def guard(self, approvals, *, observe=None):
        client = self.client()
        patches = [
            patch("t_gitlab.devplatform.read_devplatform", side_effect=approvals),
            patch("t_gitlab.core_merge._ci_assessment",
                  return_value=({"mode": "strict_profile", "gate": {"verdict": "passed"}}, [])),
            patch("t_gitlab.core_merge._discussion_assessment",
                  return_value=({"complete": True, "summary": {"has_unresolved": False}}, [])),
            patch("t_gitlab.pair_merge_guard.observe",
                  side_effect=observe or (lambda *args: dict(self.snapshot))),
        ]
        with patches[0] as devplatform, patches[1], patches[2], patches[3] as observed:
            guard = pair_guard(client, self.params)
            try:
                guard()
            except TGitlabError as error:
                return error, devplatform, observed, client
            return None, devplatform, observed, client

    def test_devplatform_approvers_satisfy_the_paired_guard(self):
        error, devplatform, observed, client = self.guard(
            lambda *args: {"approved_by": [{"user": {"id": "44444444-4444-4444-8444-444444444444", "username": "reviewer"}}],
                           "source": "devplatform", "sha": self.HEAD, "request_id": "req-1"})
        self.assertIsNone(error)
        devplatform.assert_called_once()
        self.assertIs(devplatform.call_args.args[0], client)
        self.assertEqual(devplatform.call_args.args[1:], (self.PROJECT, 12, self.HEAD))
        observed.assert_called_once()
        # Corporate approvals came from DevPlatform, never from GitLab approvals.
        self.assertFalse([call for call in self.calls if call[1].endswith("/approvals")])
        self.assertTrue([call for call in self.calls if call[1].endswith("/approval_state")])

    def test_missing_devplatform_approver_or_read_failure_stops_before_snapshot(self):
        cases = {
            "no approver": lambda *args: {"approved_by": [], "source": "devplatform",
                                          "sha": self.HEAD, "request_id": "req-2"},
            "read failed": TGitlabError("devplatform_auth", "Spirit authorization command failed",
                                        exit_code=1, details={"mutation_attempted": False}),
        }
        for name, approvals in cases.items():
            with self.subTest(case=name):
                error, _, observed, _ = self.guard(approvals)
                self.assertIsNotNone(error)
                self.assertEqual(error.code, "pair_merge_gates_changed")
                self.assertEqual(error.details["mr_url"], self.URL)
                self.assertFalse(error.details["mutation_attempted"])
                observed.assert_not_called()


class RefusalPropagationTests(unittest.TestCase):
    """The signed child receipt must keep the not-started refusal details."""

    def test_bridge_receipt_preserves_trusted_refusal_details(self):
        child = "pair-merge-0123456789abcdef0123456789abcdef"
        error = {"code": "pair_merge_gates_changed", "hint": None,
                 "details": {"mr_url": "https://gitlab.example/team/app/-/merge_requests/12",
                             "expected_sha": "a" * 40, "observed_sha": "a" * 40,
                             "blockers": ["approvals_outstanding"], "mutation_attempted": False}}
        stdout = json.dumps({"schema": "t-gitlab/1", "ok": False, "command": "merge-mr",
                             "op_id": child, "exit_code": 1, "error": error})
        receipt, exit_code, _ = _parse_receipt_from_payload(
            {"stdout": stdout, "exit_code": 1}, "job-7", child, preserve_op_id=True)
        self.assertEqual(exit_code, 1)
        self.assertEqual(receipt["op_id"], child)
        self.assertEqual(receipt["job_id"], "job-7")
        self.assertEqual(receipt["command"], "merge-mr")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"]["code"], "pair_merge_gates_changed")
        self.assertEqual(receipt["error"]["details"], error["details"])
        self.assertIs(receipt["error"]["details"]["mutation_attempted"], False)


if __name__ == "__main__":
    unittest.main()
