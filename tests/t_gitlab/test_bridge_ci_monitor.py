import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_gitlab.bridge_ci_monitor import monitor_bridge_ci
from t_gitlab.models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError
from t_gitlab.state import StateStore, compute_op_request_digest


SHA = "a" * 40
URL = "https://gitlab.example.com/group/project/-/merge_requests/1"


class BridgeMonitorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = StateStore(Path(self.temp.name))
        self.params = {"url": URL, "expected_sha": SHA, "max_polls": 3, "interval_seconds": 7, "plan": False}
        self.calls = []
        self.sleeps = []
        self.now = 100
        self.responses = ["pending", "passed"]
        self.active = False
        self.pending = False

    def sleep(self, seconds):
        self.assertFalse(self.active, "worker must have returned before pacing")
        self.sleeps.append(seconds)
        self.now += seconds

    def run_once(self, *, command, params, cfg, store, op_id):
        self.assertEqual((params["max_polls"], params["interval_seconds"]), (1, 0))
        self.assertEqual(params["expected_sha"], SHA)
        self.calls.append(op_id)
        self.active = True
        try:
            job_id = "job-" + op_id
            store.upsert_operation(op_id, {"command": command, "params": params,
                "request_digest": compute_op_request_digest(command, params), "job_id": job_id, "mode": "bridge"})
            outcome = self.responses.pop(0)
            if outcome == "worker_timeout":
                store.upsert_operation(op_id, {"status": "failed", "terminal_outcome": "worker_timeout"})
                raise TGitlabError("bridge_job_timed_out", "fixture worker timeout", exit_code=5)
            if outcome == "refused":
                store.upsert_operation(op_id, {"status": "failed", "terminal_outcome": "refused"})
                raise TGitlabError("bridge_job_refused", "fixture refused", exit_code=EXIT_INVALID)
            if outcome == "unverified":
                result = {"command": command, "mr_url": URL, "expected_sha": SHA,
                          "observed_head_sha": SHA, "outcome": "pending", "ok": False,
                          "pipeline": {"id": 8, "sha": "c" * 40, "status": "running"}}
                store.upsert_operation(op_id, {"result": result, "result_summary": {"exit_code": EXIT_UNKNOWN}})
                return result, EXIT_UNKNOWN
            if outcome == "timeout":
                raise TGitlabError("bridge_fetch_timeout", "fixture timeout", exit_code=EXIT_UNKNOWN,
                                   details={"job_id": job_id})
            code = EXIT_OK if outcome == "passed" else EXIT_BLOCKED if outcome in ("head_drift", "failed") else EXIT_UNKNOWN
            result = {"command": command, "mr_url": URL, "expected_sha": SHA,
                "observed_head_sha": "b" * 40 if outcome == "head_drift" else SHA,
                "outcome": outcome, "ok": code == EXIT_OK,
                "pipeline": {"id": 8, "sha": SHA, "status": "success" if outcome == "passed" else "running"},
                "job_diagnostics": {"sha_verified_job_ids": [99]} if outcome == "failed" else {},
                "next_actions": [{"kind": "job_log"}] if outcome == "failed" else []}
            store.upsert_operation(op_id, {"result": result, "result_summary": {"exit_code": code}})
            return result, code
        finally:
            self.active = False

    def run_monitor(self):
        return monitor_bridge_ci(params=self.params, cfg={}, store=self.store, op_id="monitor-test",
                                 run_once=self.run_once, sleep=self.sleep, clock=lambda: self.now)

    def test_running_then_success(self):
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["polls"]["used"], 2)
        self.assertEqual(len(set(self.calls)), 2)
        self.assertEqual(self.sleeps, [7])
        self.assertEqual(result["transport"]["signed_jobs"], 2)
        self.assertEqual(self.run_monitor()[1], EXIT_OK)
        self.assertEqual(len(self.calls), 2)

    def test_timeout_preserves_running_and_resume_uses_original_child(self):
        self.responses = ["pending", "timeout", "passed"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["outcome"], "pending")
        self.assertEqual(result["last_ci_observation"]["pipeline"]["id"], 8)
        self.assertTrue(result["last_ci_observation"]["observed_at"])
        self.assertEqual(result["transport"]["reason"], "bridge_fetch_timeout")
        self.assertEqual(result["polls"]["used"], 1)
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.calls[1], self.calls[2])
        self.assertEqual(len(set(self.calls)), 2)
        self.assertEqual(result["polls"]["max"], 3)
        self.assertEqual(result["polls"]["used"], 2)

    def test_terminal_worker_timeout_preserves_budget(self):
        self.responses = ["pending", "worker_timeout", "passed"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["outcome"], "pending")
        self.assertEqual(result["transport"]["status"], "worker_error")
        self.assertEqual(result["polls"]["used"], 2)
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(len(set(self.calls)), 3)

    def test_cached_terminal_refusal_consumes_parent_budget(self):
        self.responses = ["refused", "refused", "refused"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["polls"]["used"], 1)
        self.assertEqual(result["transport"]["status"], "worker_error")
        result, code = self.run_monitor()
        self.assertEqual(result["polls"]["used"], 2)
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["polls"]["used"], 3)
        self.assertEqual(result["polls"]["max"], 3)
        self.assertEqual(self.run_monitor()[0]["historical_receipt"], True)
        self.assertEqual(len(self.calls), 3)

    def test_unverifiable_terminal_receipt_consumes_parent_budget(self):
        self.params["max_polls"] = 2
        self.responses = ["unverified", "unverified"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["transport"]["reason"], "ci_observation_unverified")
        self.assertEqual(result["polls"]["used"], 1)
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertEqual(result["polls"]["used"], 2)
        self.assertFalse(result["ok"])
        self.assertEqual(self.run_monitor()[0]["historical_receipt"], True)
        self.assertEqual(len(self.calls), 2)

    def test_observation_is_lean_and_keeps_parent_budget(self):
        result, code = self.run_monitor()
        observation = result["last_ci_observation"]
        self.assertEqual(observation["pipeline"]["id"], 8)
        self.assertEqual(observation["outcome"], "passed")
        self.assertNotIn("polls", observation)
        self.assertNotIn("next_actions", observation)
        self.assertEqual(result["polls"], {"used": 2, "max": 3, "interval_seconds": 7})
        second = self.store.get_operation("monitor-test")
        self.assertEqual(second["result"]["polls"]["max"], 3)
        self.assertEqual(second["ci_monitor"]["used"], 2)

    def test_head_drift_stops(self):
        self.responses = ["pending", "head_drift", "passed"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertEqual(result["outcome"], "head_drift")
        self.assertEqual(len(self.calls), 2)

    def test_failed_keeps_diagnostics(self):
        self.responses = ["failed"]
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertEqual(result["job_diagnostics"]["sha_verified_job_ids"], [99])
        self.assertEqual(result["next_actions"][0]["kind"], "job_log")

    def test_budget_exhaustion_is_not_success(self):
        self.responses = ["pending"] * 3
        result, code = self.run_monitor()
        self.assertEqual(code, EXIT_UNKNOWN)
        self.assertFalse(result["ok"])
        self.assertEqual(result["polls"]["used"], 3)
        self.assertEqual(self.run_monitor()[1], EXIT_UNKNOWN)
        self.assertEqual(len(self.calls), 3)


if __name__ == "__main__":
    unittest.main()
