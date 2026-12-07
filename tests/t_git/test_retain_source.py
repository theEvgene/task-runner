"""Original-head retention, no force push, same-op crash recovery, CLI contracts."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.errors import TGitError
from t_git.retain_source import retain
from t_gitlab.models import TGitlabError
from t_gitlab.state import StateStore
from test_cli import call

SHA = "2" * 40
OTHER = "9" * 40
PR = "https://github.example/owner/app/pull/11"
MR = "https://gitlab.example/group/app/-/merge_requests/22"


class GitHub:
    def __init__(self):
        self.calls = []
        self.branch = None
        self.visibility = "private"
        self.ref_status = None
        self.post_mode = "ok"
        self.pr_reads = 0
        self.drift = False
        repo = {"full_name": "owner/app", "private": True,
                "html_url": "https://github.example/owner/app"}
        self.pr = {"number": 11, "html_url": PR, "merged": True, "state": "closed",
                   "merge_commit_sha": "f" * 40,
                   "head": {"ref": "feature/a", "sha": SHA, "repo": repo},
                   "base": {"ref": "main", "sha": "1" * 40, "repo": copy.deepcopy(repo)}}

    @staticmethod
    def response(status, data):
        return (0 if status < 400 else 1,
                f"HTTP/2.0 {status} Status\r\nContent-Type: application/json\r\n\r\n" + json.dumps(data), "")

    def ref(self):
        return {"ref": "refs/heads/feature/a", "object": {"type": "commit", "sha": self.branch}}

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[1:3] == ["repo", "view"]:
            return 0, json.dumps({"url": "https://github.example/owner/app",
                                  "visibility": self.visibility, "nameWithOwner": "owner/app"}), ""
        method = argv[argv.index("--method") + 1]
        endpoint = argv[argv.index("--method") + 2]
        if endpoint.endswith("pulls/11"):
            self.pr_reads += 1
            data = copy.deepcopy(self.pr)
            if self.drift and self.pr_reads > 1:
                data["head"]["sha"] = OTHER
            return self.response(200, data)
        if method == "POST":
            self.assert_post = argv
            if self.post_mode == "timeout-absent":
                raise TimeoutError("sensitive response must not be surfaced")
            self.branch = OTHER if self.post_mode == "race" else SHA
            if self.post_mode == "timeout-created":
                raise TimeoutError("lost acknowledgement")
            return self.response(201 if self.post_mode == "ok" else 422, self.ref())
        if self.ref_status:
            return self.response(self.ref_status, {"message": "not a missing branch"})
        if self.branch is None:
            return self.response(404, {"message": "Not Found"})
        return self.response(200, self.ref())

    def writes(self):
        return [argv for argv in self.calls if "--method" in argv
                and argv[argv.index("--method") + 1] != "GET"]


class RetainSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mapping = self.root / "mapping.json"
        self.mapping.write_text(json.dumps({"version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/group/app": "owner/app"}}), encoding="utf-8")
        self.config = {"schema": "t-git-retain-source/1", "github_pr": PR, "gitlab_mr": MR,
                       "mapping_file": str(self.mapping), "source_branch": "feature/a",
                       "expected_head_sha": SHA, "authorize": ["restore-source"]}
        self.runner = GitHub()
        self.state = self.root / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def run_retain(self, **kwargs):
        return retain(self.config, op_id="retain-001", runner=self.runner,
                      state_dir=self.state, **kwargs)

    def test_create_original_head_not_squash_merge_sha_and_cache_receipt(self):
        result, code = self.run_retain()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["observed_sha"], SHA)
        self.assertFalse(result["merge_completed"])
        self.assertTrue(result["creation_acknowledged"])
        self.assertIn(f"sha={SHA}", self.runner.writes()[0])
        self.assertEqual(len(self.runner.writes()), 1)
        self.assertEqual(result["next_actions"][0]["kind"], "input")
        count = len(self.runner.calls)
        again, _ = self.run_retain()
        self.assertTrue(again["cached"])
        self.assertEqual(len(self.runner.calls), count)

    def test_existing_exact_head_is_preserved_without_write(self):
        self.runner.branch = SHA
        self.assertEqual(self.run_retain()[1], 0)
        self.assertEqual(self.runner.writes(), [])

    def test_name_conflict_returns_both_shas_and_input(self):
        self.runner.branch = OTHER
        result, code = self.run_retain()
        self.assertEqual(code, 4)
        self.assertEqual(result["expected_head_sha"], SHA)
        self.assertEqual(result["observed_sha"], OTHER)
        self.assertEqual(result["next_actions"][0]["kind"], "input")
        self.assertEqual(self.runner.writes(), [])

    def test_timeout_after_creation_proves_postcondition_without_attribution(self):
        self.runner.post_mode = "timeout-created"
        result, code = self.run_retain()
        self.assertEqual(code, 0)
        self.assertFalse(result["creation_acknowledged"])
        self.assertEqual(len(self.runner.writes()), 1)

    def test_timeout_absent_same_op_never_posts_twice(self):
        self.runner.post_mode = "timeout-absent"
        first, code = self.run_retain()
        self.assertEqual(code, 3)
        self.assertEqual(first["outcome"], "creation_unknown")
        self.runner.post_mode = "ok"
        self.assertEqual(self.run_retain()[1], 3)
        self.assertEqual(len(self.runner.writes()), 1)
        self.runner.branch = SHA
        self.assertEqual(self.run_retain()[1], 0)
        self.assertEqual(len(self.runner.writes()), 1)

    def test_cli_resume_is_executable_and_keeps_same_journal_after_unavailable_read(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        self.runner.post_mode = "timeout-absent"
        args = ["retain-source", "--config", str(path), "--op-id", "retain-001",
                "--state-dir", str(self.state)]
        code, result = call(args, self.runner)
        self.assertEqual(code, 3, result)
        action = result["next_actions"][0]
        self.assertEqual(action["command"], "t-git retain-source")
        self.assertEqual(action["args"], {"config": str(path), "op_id": "retain-001",
                                          "state_dir": str(self.state)})
        resume = ["retain-source"]
        for key, value in action["args"].items():
            resume += ["--" + key.replace("_", "-"), value]
        self.runner.ref_status = 503
        code, result = call(resume, self.runner)
        self.assertEqual(code, 3, result)
        self.assertEqual(result["outcome"], "creation_unknown")
        self.assertEqual(result["observation_error"], "github_ref_unavailable")
        self.assertEqual(result["next_actions"][0]["args"], action["args"])
        self.runner.ref_status, self.runner.branch = None, SHA
        self.assertEqual(call(resume, self.runner)[0], 0)
        self.assertEqual(len(self.runner.writes()), 1)

    def test_nonexact_op_id_is_refused_before_state_or_network(self):
        for op_id in (" retain-001", "retain-001\t", None):
            with self.subTest(op_id=op_id), self.assertRaises(TGitError) as raised:
                retain(self.config, op_id=op_id, runner=self.runner, state_dir=self.state)
            self.assertEqual(raised.exception.code, "invalid_op_id")
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.state.exists())

    def test_racing_branch_creation_never_rewrites_it(self):
        self.runner.post_mode = "race"
        result, code = self.run_retain()
        self.assertEqual(code, 4)
        self.assertEqual(result["observed_sha"], OTHER)
        self.assertEqual(len(self.runner.writes()), 1)

    def test_concurrent_same_op_creates_once_under_real_state_lock(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.run_retain) for _ in range(2)]
            self.assertEqual([f.result()[1] for f in futures], [0, 0])
        self.assertEqual(len(self.runner.writes()), 1)

    def test_non_404_error_is_not_absence(self):
        for status in (401, 403, 429, 500):
            with self.subTest(status=status):
                self.runner.ref_status = status
                with self.assertRaises(TGitError) as raised:
                    self.run_retain()
                self.assertEqual(raised.exception.exit_code, 3)
        self.assertEqual(self.runner.writes(), [])

    def test_malformed_http_or_ref_shape_is_unknown_and_never_creates(self):
        malformed = [
            (0, "not an HTTP response", ""),
            (0, "HTTP/no-status\n\n{}", ""),
            self.runner.response(999, {}),
            (1, "HTTP/2 200 OK\n\n{}", ""),
            self.runner.response(200, []),
            self.runner.response(200, {"ref": "refs/heads/feature/a", "object": ["commit"]}),
        ]
        upstream = self.runner
        for response in malformed:
            def runner(argv):
                if "--method" in argv and "/git/ref/heads/" in argv[argv.index("--method") + 2]:
                    return response
                return upstream(argv)
            with self.subTest(response=response), self.assertRaises(TGitError) as raised:
                retain(self.config, op_id="retain-001", runner=runner, state_dir=self.state)
            self.assertEqual(raised.exception.exit_code, 3)
        self.assertEqual(self.runner.writes(), [])

    def test_malformed_pr_identity_is_typed_unknown(self):
        self.runner.pr["head"] = ["unexpected"]
        with self.assertRaises(TGitError) as raised:
            self.run_retain()
        self.assertEqual(raised.exception.code, "github_response_unknown")
        self.assertEqual(raised.exception.exit_code, 3)
        self.assertEqual(self.runner.writes(), [])

    def test_malformed_create_ack_only_succeeds_after_exact_readback(self):
        upstream = self.runner
        def malformed_ack(argv):
            response = upstream(argv)
            if "POST" in argv:
                return upstream.response(201, {"ref": "refs/heads/feature/a", "object": ["bad"]})
            return response
        result, code = retain(self.config, op_id="retain-001", runner=malformed_ack, state_dir=self.state)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["observed_sha"], SHA)
        self.assertFalse(result["creation_acknowledged"])
        self.assertEqual(len(self.runner.writes()), 1)

    def test_pr_drift_before_create_refuses(self):
        self.runner.drift = True
        with self.assertRaises(TGitError) as raised:
            self.run_retain()
        self.assertEqual(raised.exception.code, "github_source_changed")
        self.assertEqual(self.runner.writes(), [])

    def test_fork_and_public_mirror_are_refused(self):
        self.runner.pr["head"]["repo"] = {"full_name": "another/app"}
        with self.assertRaises(TGitError):
            self.run_retain()
        self.runner.visibility = "public"
        with self.assertRaises(TGitError):
            self.run_retain()
        self.assertEqual(self.runner.writes(), [])

    def test_not_merged_is_refused(self):
        self.runner.pr["merged"] = False
        with self.assertRaises(TGitError) as raised:
            self.run_retain()
        self.assertEqual(raised.exception.code, "github_pr_not_merged")
        self.assertEqual(self.runner.writes(), [])

    def test_same_id_changed_sha_is_refused_before_network(self):
        self.run_retain()
        count = len(self.runner.calls)
        self.config["expected_head_sha"] = OTHER
        with self.assertRaises(TGitError) as raised:
            self.run_retain()
        self.assertEqual(raised.exception.code, "operation_request_conflict")
        self.assertEqual(len(self.runner.calls), count)

    def test_journal_attempt_exists_before_post(self):
        upstream = self.runner
        def guarded(argv):
            if "POST" in argv:
                self.assertTrue(StateStore(self.state).get_operation("retain-001")["attempted"])
            return upstream(argv)
        self.runner = guarded
        self.assertEqual(self.run_retain()[1], 0)

    def test_ack_journal_failure_retains_attempt_and_same_op_recovery(self):
        original = StateStore.upsert_operation
        def fail_ack(store, op_id, fields):
            if "creation_acknowledged" in fields:
                raise TGitlabError("state_unwritable", "fixture failed durable acknowledgement")
            return original(store, op_id, fields)
        with patch.object(StateStore, "upsert_operation", fail_ack):
            with self.assertRaises(TGitError) as raised:
                self.run_retain()
        self.assertEqual(raised.exception.code, "state_unwritable")
        self.assertEqual(raised.exception.exit_code, 3)
        self.assertEqual(raised.exception.next_actions[0]["args"], {"op_id": "retain-001"})
        self.assertTrue(StateStore(self.state).get_operation("retain-001")["attempted"])
        result, code = self.run_retain()
        self.assertEqual(code, 0, result)
        self.assertFalse(result["creation_acknowledged"])
        self.assertEqual(len(self.runner.writes()), 1)

    def test_plan_and_missing_id_cli_are_offline(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        code, result = call(["retain-source", "--config", str(path), "--op-id", "plan-001", "--plan"], self.runner)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["planned"])
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.state.exists())
        code, result = call(["retain-source", "--config", str(path)], self.runner)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "missing_op_id")


if __name__ == "__main__":
    unittest.main()
