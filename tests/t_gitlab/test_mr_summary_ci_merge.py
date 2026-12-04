"""Offline tests for multi-MR summary, bounded post-push CI wait, and guarded merge."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_gitlab.bridge_stage import build_lenovo_argv  # noqa: E402
from gitlab_fakes import (  # noqa: E402
    FakeGitLab,
    KEY1,
    MERGE_SHA,
    SHA1,
    SHA2,
    SQUASH_SHA,
    URL1,
    URL2,
    add_success_pipeline,
    run_cli,
)


class SummaryTests(unittest.TestCase):
    def test_unavailable_mr_does_not_erase_other_results(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["mr-summary", "--url", URL1, "--url", URL2,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(out["results"]), 2)
        self.assertEqual(out["results"][0]["outcome"], "summarized")
        self.assertEqual(out["results"][0]["head_sha"]["observed"], SHA1)
        self.assertEqual(out["results"][0]["pipeline"]["id"], 7)
        self.assertEqual(out["results"][1]["outcome"], "unavailable")
        self.assertEqual(out["summary"]["unavailable"], 1)
        self.assertEqual(out["summary"]["summarized"], 1)

    def test_summary_reports_merge_blockers_and_required_checks(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
        fake.discussions[KEY1] = [
            {"id": "d1", "notes": [{"id": 1, "resolvable": True, "resolved": False}]}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["mr-summary", "--url", URL1, "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        result = out["results"][0]
        codes = {blocker["code"] for blocker in result["merge_blockers"]}
        self.assertIn("discussions_not_resolved", codes)
        self.assertIn("approval_rule:review", codes)
        self.assertEqual(
            result["required_checks"],
            [{"kind": "approval", "name": "review", "satisfied": False},
             {"kind": "ci", "name": "pipeline", "status": "success", "satisfied": True}],
        )


class CiWaitTests(unittest.TestCase):
    def test_terminal_failure_returns_sha_verified_evidence_actions(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.pipelines[KEY1] = [{"id": 8, "sha": SHA1, "status": "failed"}]
        fake.details[8] = {"id": 8, "sha": SHA1, "status": "failed", "web_url": "https://x/p/8"}
        fake.jobs[8] = [
            {"id": 80, "name": "e2e", "status": "failed", "commit": {"id": SHA1}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "3",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["polls"]["used"], 1)
        self.assertEqual(out["job_diagnostics"]["failed_job_ids"], [80])
        kinds = {action["kind"] for action in out["next_actions"]}
        self.assertEqual(kinds, {"job_log", "attempt_summary"})
        for command in out["job_diagnostics"]["evidence_commands"]:
            self.assertIn(f"--expected-sha {SHA1}", command)

    def test_head_drift_stops_before_pipeline_read(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA2)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["outcome"], "head_drift")
        self.assertEqual(out["observed_head_sha"], SHA2)
        self.assertEqual(out["polls"]["used"], 1)

    def test_absence_then_success_and_pending_budget(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.pipeline_frames = [
            [],
            [{"id": 9, "sha": SHA1, "status": "success"}],
        ]
        fake.details[9] = {"id": 9, "sha": SHA1, "status": "success", "web_url": "https://x/p/9"}
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "3",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual((code, out["outcome"], out["polls"]["used"]), (0, "passed", 2))

        fake2 = FakeGitLab()
        fake2.add_mr(KEY1, SHA1)
        fake2.pipelines[KEY1] = [{"id": 10, "sha": SHA1, "status": "running"}]
        fake2.details[10] = {"id": 10, "sha": SHA1, "status": "running", "web_url": "https://x/p/10"}
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "2",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake2,
            )
        self.assertEqual((code, out["outcome"], out["polls"]["used"]), (3, "pending", 2))


class MergeTests(unittest.TestCase):
    def _ready(self, fake: FakeGitLab) -> None:
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.approvals[KEY1] = {"approved_by": [{"user": {"username": "reviewer"}}]}
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}

    def test_blocked_merge_never_posts_and_lists_blockers(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
        fake.discussions[KEY1] = [
            {"id": "d1", "notes": [{"id": 1, "resolvable": True, "resolved": False}]}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["verdict"], "blocked")
        codes = {blocker["code"] for blocker in out["blockers"]}
        self.assertIn("approval_rule_unsatisfied", codes)
        self.assertIn("discussions_not_resolved", codes)
        self.assertEqual(fake.merge_calls, [])

    def test_guarded_merge_pins_sha_and_verifies_resulting_sha(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--squash", "--remove-source-branch",
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["resulting_sha"], SQUASH_SHA)
        self.assertEqual(fake.merge_calls, [
            {"sha": SHA1, "squash": True, "should_remove_source_branch": True}
        ])

    def test_plan_offline_has_no_gitlab_read_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--plan",
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log"),
                 "--config", str(Path(tmp) / "missing.json")],
                None,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["planned"])
        self.assertEqual(out["controls"], {"squash": True, "remove_source_branch": False})

    def test_unknown_merge_result_is_recovered_by_same_op_readback(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        fake.merge_behavior = "leave_open"
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")]
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--op-id", "mergeop1", *common],
                fake,
            )
            self.assertEqual(code, 5)
            self.assertEqual(out["error"]["code"], "merge_mr_unconfirmed")
            fake.mrs[KEY1].update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA,
            )
            code, out = run_cli(["resume", "--op-id", "mergeop1", *common], fake)
        self.assertEqual(code, 0)
        self.assertTrue(out["reconciled"])
        self.assertEqual(out["resulting_sha"], SQUASH_SHA)


class BridgeSelectorTests(unittest.TestCase):
    CFG = {"lenovo_checkout": "C:\\repo", "lenovo_python": "python.exe"}

    def test_mr_summary_repeats_url_selector_and_carries_budget(self) -> None:
        argv, _ = build_lenovo_argv(
            "mr-summary",
            {"url": [URL1, URL2], "max_mrs": 20},
            self.CFG,
            "summaryop",
        )
        self.assertEqual(argv.count("--url"), 2)
        self.assertEqual(argv[argv.index("--max-mrs") + 1], "20")

    def test_ci_wait_carries_bounded_poll_options(self) -> None:
        argv, _ = build_lenovo_argv(
            "ci-wait",
            {"url": URL1, "expected_sha": SHA1, "max_polls": 3, "interval_seconds": 15},
            self.CFG,
            "ciwaitop",
        )
        self.assertEqual(argv[argv.index("--max-polls") + 1], "3")
        self.assertEqual(argv[argv.index("--interval-seconds") + 1], "15")

    def test_merge_mr_preserves_squash_and_branch_controls(self) -> None:
        argv, _ = build_lenovo_argv(
            "merge-mr",
            {"url": URL1, "expected_sha": SHA1, "squash": True,
             "remove_source_branch": True, "keep_source_branch": False},
            self.CFG,
            "mergeop2",
        )
        self.assertIn("--squash", argv)
        self.assertIn("--remove-source-branch", argv)
        self.assertNotIn("--no-squash", argv)


if __name__ == "__main__":
    unittest.main()
