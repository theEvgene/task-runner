import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_slice_discussions_reply import FakeGitLabAPI, _run_cli
from t_gitlab.bridge_runner import fetch_and_reconcile_job, fetch_pending_reconcile_job
from t_gitlab.core_reconcile import reconcile_mutation_readback
from t_gitlab.gitlab_client import GitLabClient
from t_gitlab.state import StateStore
from t_gitlab.write_baseline import prewrite_snapshot_reply

URL = "https://gitlab.corp.internal/platform/task-runner/-/merge_requests/88"


class ReplyIdentityRegressionTests(unittest.TestCase):
    def test_incomplete_note_baseline_refuses_post(self):
        api = FakeGitLabAPI()
        del api.discussions[0]["notes"][0]["id"]
        code, result = _run_cli([
            "reply", "--mode", "lenovo-local", "--url", URL, "--discussion-id", "disc-bot-1",
            "--body", "ack", "--state-dir", str(self.root), "--log-file", str(self.root / "log"),
        ], GitLabClient(runner=api))
        self.assertEqual(code, 1)
        self.assertEqual(result["error"]["code"], "reply_baseline_incomplete")
        self.assertFalse(any(call["method"] == "POST" for call in api.calls))

    def test_foreign_discussion_cannot_verify_a_matching_reply(self):
        actor = {"username": "agent-bot"}
        note = {"id": 998, "author": actor, "body": "done"}
        record = {"command": "reply", "op_id": "op-one", "params": {"url": URL, "discussion_id": "thread", "body": "done"},
                  "pre_write": {"actor": actor["username"], "existing_note_ids": [100]}}
        with patch.object(GitLabClient, "get", side_effect=[actor, {"id": "other", "notes": [note]}]):
            baseline = prewrite_snapshot_reply(GitLabClient(), mr_url=URL, discussion_id="thread")
        self.assertFalse(baseline["baseline_complete"])
        with patch.object(GitLabClient, "get", side_effect=[actor, {"id": "other", "notes": [note]}]):
            result, code = reconcile_mutation_readback(GitLabClient(), record)
        self.assertEqual(code, 5)
        self.assertNotIn("note_url", result)

    def test_interrupted_reply_excludes_notes_seen_immediately_before_post(self):
        api = FakeGitLabAPI()
        api.drop_next_post_readback = api.fail_after_post = True
        reads = 0

        def runner(argv, **kwargs):
            nonlocal reads
            if argv[-1].endswith("/disc-bot-1"):
                reads += 1
                if reads == 2:
                    api.discussions[0]["notes"].append({"id": 800, "author": api.user, "body": "ack"})
            return api(argv, **kwargs)

        client = GitLabClient(runner=runner)
        args = ["--mode", "lenovo-local", "--op-id", "racing-reply", "--state-dir", str(self.root),
                "--log-file", str(self.root / "log")]
        code, _ = _run_cli(["reply", "--url", URL, "--discussion-id", "disc-bot-1", "--body", "ack", *args], client)
        self.assertEqual(code, 5)
        code, payload = _run_cli(["resume", *args], client)
        self.assertEqual(code, 5)
        self.assertNotIn("note_url", payload)
        self.assertEqual(sum(call["method"] == "POST" for call in api.calls), 1)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = StateStore(self.root)

    def test_invalid_snapshot_never_reads_or_changes_state(self):
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        common = ["--state-dir", str(self.root), "--log-file", str(self.root / "log")]
        for op in ("op-one", "op-two"):
            code, _ = _run_cli(["reply", "--url", URL, "--discussion-id", "disc-bot-1",
                                "--body", op, "--op-id", op] + common, client)
            self.assertEqual(code, 0)
        before = self.store.get_operation("op-one")
        other = self.store.get_operation("op-two")
        snapshot = {k: before[k] for k in ("op_id", "command", "params", "pre_write")}
        path = self.root / "snapshot.json"
        calls = len(fake.calls)
        for key, value in (("op_id", "op-two"), ("command", "resolve"), ("params", other["params"]),
                           ("op_id", None), ("params", [1]), ("pre_write", [1])):
            with self.subTest(field=key, value=value):
                path.write_text(json.dumps({**snapshot, key: value}), encoding="utf-8")
                code, payload = _run_cli(["resume", "--op-id", "op-one", "--reconcile-file", str(path)] + common, client)
                self.assertEqual(code, 2)
                self.assertIn("error", payload)
                self.assertEqual(len(fake.calls), calls)
                self.assertEqual(self.store.get_operation("op-one"), before)

    def test_invalid_error_receipt_is_unknown_without_url_or_resubmit(self):
        record = self.store.upsert_operation("op-one", {"command": "reply", "params": {"url": URL, "discussion_id": "disc-bot-1"}, "status": "unknown"})
        args = dict(cfg={"queue_dir": str(self.root), "wait": 1, "poll": 1}, store=self.store, key=b"test")
        receipt = {"command": "reply", "op_id": "op-one", "mr_url": URL, "ok": False}
        for fields in ({"op_id": "op-two", "note_url": URL + "#note_902", "note_id": 902}, {"mr_url": 123}):
            for pending in (False, True):
                for exit_code in (2, 5):
                    with self.subTest(fields=fields, pending=pending, exit_code=exit_code):
                        stdout = json.dumps({**receipt, **fields, "exit_code": exit_code})
                        envelope = {"status": "completed", "exit_code": 0, "stdout": stdout}
                        with patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=envelope), patch("t_gitlab.bridge_runner.bridge.submit_job") as submit:
                            if pending:
                                result, code = fetch_pending_reconcile_job(rec_job_id="b" * 32, op_record=record, **args)
                            else:
                                result, code = fetch_and_reconcile_job(job_id="b" * 32, op_id="op-one", **args)
                        self.assertEqual(code, 5)
                        self.assertNotIn("note_url", result)
                        self.assertEqual(self.store.get_operation("op-one")["status"], "unknown")
                        submit.assert_not_called()
