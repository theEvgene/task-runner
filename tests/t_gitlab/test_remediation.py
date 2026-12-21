"""Real CLI remediation composition: evidence, bounded writes and same-ID recovery."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.t_gitlab.gitlab_fakes import KEY1, SHA1, SHA2, URL1, run_cli
from tests.t_gitlab.remediation_fakes import RemediationGitLab, inputs
from t_gitlab.state import StateStore


class RemediationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fake = RemediationGitLab()
        self.argv, self.common, self.decisions, self.profile = inputs(self.root, self.fake)

    def run_intent(self, *extra):
        return run_cli([*self.argv, *extra], self.fake)

    def resume(self):
        return run_cli(["resume", "--op-id", "remediation-test", *self.common], self.fake)

    def test_standalone_guarded_resolve_refuses_without_provider_calls(self):
        argv = [
            "resolve", "--url", URL1, "--discussion-id", "disc1",
            "--require-approval", "--expected-sha", SHA1,
            "--discussion-sha256", "a" * 64, *self.common,
        ]
        code, result = run_cli(argv, self.fake)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["error"]["code"], "discussion_resolution_not_atomic")
        self.assertEqual(self.fake.reads, 0)
        self.assertEqual(self.fake.writes, [])

    def test_exact_approved_actions_then_strict_ready_cached_without_writes(self):
        code, result = self.run_intent()
        self.assertEqual((code, result["verdict"]), (0, "ready"), result)
        self.assertEqual(self.fake.writes, [("retry", 80)])
        self.assertEqual([step["status"] for step in result["steps"]], ["completed"])
        self.assertEqual(result["evidence"]["head_sha"]["observed"], SHA1)
        self.assertFalse(result["cached"])
        self.assertIsNotNone(result["observed_at"])
        reads = self.fake.reads
        for invoke in (self.run_intent, self.resume):
            code, replay = invoke()
            self.assertEqual(code, 0, replay)
            self.assertTrue(replay["resumed"])
            self.assertTrue(replay["cached"])
            self.assertEqual(replay["observed_at"], result["observed_at"])
        self.assertEqual(self.fake.reads, reads)
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(self.fake.merge_calls, [])

    def test_offline_plan_and_validate_touch_neither_api_nor_operation(self):
        code, planned = self.run_intent("--plan")
        self.assertEqual(code, 0, planned)
        self.assertEqual([item["command"] for item in planned["actions"]], ["job-retry"])
        self.assertEqual(planned["refused_actions"], [])
        self.assertEqual(self.fake.reads, 0)
        self.assertIsNone(StateStore(self.root / "state").get_operation("remediation-test"))
        code, valid = run_cli(["validate", "--target-command", *self.argv], self.fake)
        self.assertEqual(code, 0, valid)
        self.assertEqual(self.fake.reads, 0)
        self.assertIn("--decisions-file", valid["next_actions"][0]["command"])

    def test_guarded_retry_reads_approval_for_exact_corporate_sha(self):
        from unittest.mock import patch
        from t_gitlab.models import TGitlabError
        from t_gitlab.remediation_guard import guard_retry

        url = URL1.replace("gitlab.corp.internal", "gitlab.tcsbank.ru")
        selected = self.fake.jobs[8][0]
        with patch("t_gitlab.devplatform.read_devplatform", return_value={
            "approved_by": [{"user": {"id": "44444444-4444-4444-8444-444444444444", "username": "reviewer"}}],
        }) as read:
            guard_retry(self.fake, url, SHA1, selected, 8)
            read.assert_called_once_with(self.fake, KEY1[0], int(KEY1[1]), SHA1)
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=TGitlabError(
            "devplatform_head_mismatch", "Different approval revision",
        )) as read:
            with self.assertRaises(TGitlabError) as refused:
                guard_retry(self.fake, url, SHA1, selected, 8)
            read.assert_called_once_with(self.fake, KEY1[0], int(KEY1[1]), SHA1)
            self.assertEqual(refused.exception.code, "remediation_approval_required")
            self.assertFalse(refused.exception.details["mutation_attempted"])
        self.assertEqual(self.fake.writes, [])

    def test_approval_missing_returns_input_then_same_intent_can_resume(self):
        self.fake.approve(False)
        code, blocked = self.run_intent()
        self.assertEqual(code, 1, blocked)
        self.assertEqual(blocked["input"]["reason_code"], "remediation_approval_required")
        self.assertEqual(self.fake.writes, [])
        self.fake.approve()
        code, result = self.resume()
        self.assertEqual(code, 0, result)
        self.assertEqual(len(self.fake.writes), 1)

    def test_discussion_selection_is_refused_before_any_provider_call(self):
        self.fake.discussions[KEY1] = [{"id": "thread1", "notes": [
            {"id": 71, "body": "Handle empty input", "author": {"username": "reviewer"},
             "system": False, "resolvable": True, "resolved": False}]}]
        self.argv, self.common, self.decisions, self.profile = inputs(self.root, self.fake)
        code, result = self.run_intent()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["reason"], "discussion_resolution_not_atomic")
        self.assertEqual(result["input"]["reason_code"], "discussion_resolution_not_atomic")
        self.assertEqual(result["input"]["required_action"],
                         "resolve_selected_threads_manually_then_start_new_operation")
        self.assertFalse(result["mutation_attempted"])
        self.assertEqual(result["steps"], [])
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(self.fake.reads, 0)
        code, replay = self.resume()
        self.assertEqual(code, 1, replay)
        self.assertEqual(replay["reason"], "discussion_resolution_not_atomic")
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(self.fake.reads, 0)

    def test_plan_marks_discussion_selection_refused(self):
        self.fake.discussions[KEY1] = [{"id": "thread1", "notes": [
            {"id": 71, "body": "Handle empty input", "author": {"username": "reviewer"},
             "system": False, "resolvable": True, "resolved": False}]}]
        self.argv, self.common, self.decisions, self.profile = inputs(self.root, self.fake)
        code, planned = self.run_intent("--plan")
        self.assertEqual(code, 0, planned)
        self.assertEqual([item["command"] for item in planned["actions"]], ["job-retry"])
        self.assertEqual(planned["refused_actions"][0]["discussion_id"], "thread1")
        self.assertEqual(planned["refused_actions"][0]["reason_code"], "discussion_resolution_not_atomic")
        self.assertEqual(self.fake.reads, 0)

    def test_head_drift_refuses_all_mutations(self):
        self.fake.mrs[KEY1]["sha"] = SHA2
        code, result = self.run_intent()
        self.assertEqual(code, 1, result)
        self.assertEqual(self.fake.writes, [])
        self.assertTrue(any(item["code"] == "head_drift" for item in result["input"]["blockers"]))

    def test_incomplete_pagination_and_unreadable_approval_evidence_refuse_writes(self):
        from unittest.mock import patch
        paginate = self.fake.paginate

        def partial(host, path):
            result = paginate(host, path)
            if path.endswith("/discussions"):
                result["completeness"]["comprehensive"] = False
            return result

        with patch.object(self.fake, "paginate", partial):
            code, result = self.run_intent()
        self.assertEqual(code, 6, result)
        self.assertEqual(self.fake.writes, [])
        self.fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": -1, "approved": True}]}
        code, result = self.resume()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["reason"], "remediation_approval_required")
        self.assertEqual(self.fake.writes, [])

    def test_withdrawn_approval_after_retry_blocks_final_readiness(self):
        self.fake.after_retry = lambda: self.fake.approve(False)
        code, result = self.run_intent()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["reason"], "merge_blockers_remaining")
        self.assertEqual(self.fake.writes, [("retry", 80)])
        self.fake.approve()
        code, ready = self.resume()
        self.assertEqual(code, 0, ready)
        self.assertEqual(self.fake.writes, [("retry", 80)])

    def test_pending_ci_returns_input_then_rechecks_without_another_retry(self):
        self.fake.retry_status = "running"
        code, result = self.run_intent()
        self.assertEqual((code, result["reason"]), (1, "merge_blockers_remaining"), result)
        self.assertTrue(result["input"]["blockers"])
        self.fake.details[8]["status"] = self.fake.pipelines[KEY1][0]["status"] = "success"
        self.fake.jobs[8][1]["status"] = "success"
        code, ready = self.resume()
        self.assertEqual(code, 0, ready)
        self.assertEqual(len(self.fake.writes), 1)

    def test_known_deployment_job_is_never_retried(self):
        self.fake.jobs[8][0]["environment"] = {"name": "production"}
        code, result = self.run_intent()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["reason"], "remediation_retry_unsafe")
        self.assertEqual(self.fake.writes, [])

    def test_acknowledged_retry_readback_failure_recovers_original_new_job(self):
        self.fake.fail_new_job_read = True
        code, pending = self.run_intent()
        self.assertEqual(code, 5, pending)
        child_id = pending["steps"][0]["op_id"]
        code, ready = self.resume()
        self.assertEqual(code, 0, ready)
        self.assertEqual(ready["steps"][0]["op_id"], child_id)
        self.assertEqual(len(self.fake.writes), 1)

    def test_unacknowledged_retry_stays_unknown_with_same_child_no_second_post(self):
        self.fake.lose_retry_ack = True
        code, pending = self.run_intent()
        self.assertEqual(code, 5, pending)
        child_id = pending["steps"][0]["op_id"]
        for _ in range(2):
            code, pending = self.resume()
            self.assertEqual(code, 5, pending)
            self.assertEqual(pending["steps"][0]["op_id"], child_id)
        self.assertEqual(self.fake.writes, [("retry", 80)])

    def test_changed_decisions_cannot_rebind_original_intent(self):
        self.fake.retry_status = "running"
        self.run_intent()
        content = json.loads(self.decisions.read_text())
        content["jobs"] = []
        self.decisions.write_text(json.dumps(content))
        code, result = self.run_intent()
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "op_id_request_mismatch")
        self.assertEqual(len(self.fake.writes), 1)


if __name__ == "__main__":
    unittest.main()
