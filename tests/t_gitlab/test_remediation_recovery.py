"""Crash boundaries and guard failures use existing durable operation ownership."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.t_gitlab.gitlab_fakes import KEY1, run_cli
from tests.t_gitlab.remediation_fakes import RemediationGitLab, inputs
from t_gitlab import cli_exec
from t_gitlab.state import StateStore


class RemediationRecoveryTests(unittest.TestCase):
    def test_crash_before_or_after_child_dispatch_reuses_reserved_child(self):
        for after in (False, True):
            with self.subTest(after_dispatch=after), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fake = RemediationGitLab()
                argv, common, _, _ = inputs(root, fake)
                execute = cli_exec.execute_local

                def interrupted(command, *args, **kwargs):
                    if command != "job-retry":
                        return execute(command, *args, **kwargs)
                    if after:
                        execute(command, *args, **kwargs)
                    raise KeyboardInterrupt("simulated process death")

                with patch.object(cli_exec, "execute_local", interrupted):
                    with self.assertRaises(KeyboardInterrupt):
                        run_cli(argv, fake)
                parent = StateStore(root / "state").get_operation("remediation-test")
                child_id = parent["steps"][0]["op_id"]
                self.assertEqual(parent["steps"][0]["status"], "unknown")
                code, result = run_cli(["resume", "--op-id", "remediation-test", *common], fake)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["steps"][0]["op_id"], child_id)
                self.assertEqual(fake.writes, [("retry", 80)])

    def test_fresh_lenovo_guard_refusal_allows_only_a_known_no_write_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            argv, common, _, _ = inputs(root, fake)
            execute = cli_exec.execute_local

            def withdraw(command, *args, **kwargs):
                if command == "job-retry":
                    fake.approve(False)
                return execute(command, *args, **kwargs)

            with patch.object(cli_exec, "execute_local", withdraw):
                code, refused = run_cli(argv, fake)
            self.assertEqual(code, 1, refused)
            self.assertEqual(fake.writes, [])
            self.assertEqual(refused["steps"][0]["status"], "blocked")
            fake.approve()
            code, ready = run_cli(["resume", "--op-id", "remediation-test", *common], fake)
            self.assertEqual(code, 0, ready)
            self.assertEqual(ready["steps"][0]["attempt"], 2)
            self.assertNotEqual(ready["steps"][0]["op_id"], refused["steps"][0]["op_id"])
            self.assertEqual(len(fake.writes), 1)

    def test_discussion_selection_is_refused_without_provider_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            fake.discussions[KEY1] = [{"id": "thread1", "notes": [
                {"id": 71, "body": "Handle empty input", "author": {"username": "reviewer"},
                 "system": False, "resolvable": True, "resolved": False}]}]
            argv, common, _, _ = inputs(root, fake)
            for _ in range(3):
                code, refused = run_cli(argv, fake)
                self.assertEqual(code, 1, refused)
                self.assertEqual(refused["reason"], "discussion_resolution_not_atomic")
                self.assertEqual(refused["steps"], [])
                self.assertFalse(refused["mutation_attempted"])
            code, resumed = run_cli(["resume", "--op-id", "remediation-test", *common], fake)
            self.assertEqual(code, 1, resumed)
            self.assertEqual(resumed["reason"], "discussion_resolution_not_atomic")
            self.assertEqual(fake.writes, [])
            self.assertEqual(fake.reads, 0)

    def test_no_write_attempts_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            argv, common, _, _ = inputs(root, fake)
            fake.jobs[8][0]["environment"] = {"name": "production"}
            for _ in range(3):
                code, refused = run_cli(argv, fake)
                self.assertEqual(code, 1, refused)
                self.assertEqual(refused["reason"], "remediation_retry_unsafe")
            code, exhausted = run_cli(["resume", "--op-id", "remediation-test", *common], fake)
            self.assertEqual(code, 1, exhausted)
            self.assertEqual(exhausted["reason"], "remediation_attempt_budget_exhausted")
            self.assertEqual(fake.writes, [])

    def test_profile_bytes_cannot_change_mid_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            argv, common, _, profile = inputs(root, fake)
            fake.retry_status = "running"
            run_cli(argv, fake)
            profile.write_text(json.dumps({"required_jobs": ["other"]}))
            code, result = run_cli(["resume", "--op-id", "remediation-test", *common], fake)
            self.assertNotEqual(code, 0, result)
            self.assertTrue(result["input"]["blockers"])
            self.assertEqual(len(fake.writes), 1)


if __name__ == "__main__":
    unittest.main()
