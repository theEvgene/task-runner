"""Unit tests for pure GitLab MR diagnostics."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.mr_diagnostics import diagnose  # noqa: E402


TARGET_URL = "https://gitlab.example.com/group/repo/-/merge_requests/706"


def _codes(result: dict) -> set[str]:
    return {item["code"] for item in result["issues"]}


class MrDiagnosticsTests(unittest.TestCase):
    def test_mr_706_merge_error_and_rebase_failed_even_draft_green_ci_no_conflicts(self) -> None:
        mr = {
            "iid": 706,
            "sha": "a" * 40,
            "detailed_merge_status": "draft_status",
            "has_conflicts": False,
            "merge_error": "Rebase failed: could not apply commit",
            "head_pipeline": {"id": 9001, "status": "success", "sha": "a" * 40},
        }
        result = diagnose(
            mr,
            approvals={"approvals_left": 0, "approvals_required": 1, "approved_by": [{"user": {"username": "alice"}}]},
            discussions=[],
            checks=[],
            target=TARGET_URL,
        )
        codes = _codes(result)
        self.assertIn("merge_error", codes)
        self.assertIn("rebase_failed", codes)
        self.assertEqual(result["unknown"], [])
        for issue in result["issues"]:
            self.assertTrue(issue["next_actions"])
            self.assertTrue(any(TARGET_URL in act["command"] for act in issue["next_actions"]))

    def test_concurrent_conflicts_rebase_required_behind_by_unresolved_approvals_ci_external(self) -> None:
        mr = {
            "iid": 707,
            "sha": "b" * 40,
            "detailed_merge_status": "need_rebase",
            "has_conflicts": True,
            "behind_by": 4,
            "head_pipeline": {"id": 9002, "status": "failed", "sha": "c" * 40},
        }
        approvals = {"approvals_left": 2, "approvals_required": 3, "approved_by": [{"user": {"username": "bob"}}]}
        discussions = [
            {"id": "d1", "notes": [{"resolvable": True, "resolved": False}]},
            {"id": "d2", "notes": [{"resolvable": True, "resolved": True}]},
        ]
        checks = [
            {"id": 1, "name": "sec-scan", "status": "failed"},
            {"id": 2, "name": "compliance", "status": "pending"},
        ]
        result = diagnose(
            mr,
            approvals=approvals,
            discussions=discussions,
            checks=checks,
            target=TARGET_URL,
        )
        codes = _codes(result)
        self.assertEqual(
            codes,
            {
                "conflicts",
                "rebase_required",
                "behind_by",
                "unresolved_discussions",
                "missing_approvals",
                "ci_stale",
                "ci_failed",
                "external_check_failed",
                "external_check_pending",
            },
        )
        by_code = {item["code"]: item for item in result["issues"]}
        self.assertEqual(by_code["behind_by"]["evidence"]["behind_by"], 4)
        self.assertEqual(by_code["unresolved_discussions"]["evidence"]["unresolved_count"], 1)
        self.assertEqual(by_code["missing_approvals"]["evidence"]["missing_count"], 2)

    def test_ci_running_and_missing_and_unknown_inputs(self) -> None:
        mr_running = {
            "sha": "d" * 40,
            "head_pipeline": {"id": 10, "status": "running", "sha": "d" * 40},
        }
        res_running = diagnose(mr_running)
        self.assertIn("ci_running", _codes(res_running))
        unknown_fields = {u["field"] for u in res_running["unknown"]}
        self.assertEqual(unknown_fields, {"discussions", "approvals", "checks"})

        mr_missing = {"sha": "e" * 40}
        res_missing = diagnose(mr_missing, approvals={"approvals_left": 0}, discussions=[], checks=[])
        self.assertIn("ci_missing", _codes(res_missing))
        self.assertEqual(res_missing["unknown"], [])


if __name__ == "__main__":
    unittest.main()
