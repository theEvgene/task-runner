"""Verify reply note identities on write and recovery."""

import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.core_reconcile import reconcile_mutation_readback  # noqa: E402
from t_gitlab.core_write import reply_discussion  # noqa: E402
from t_gitlab.models import EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402
from test_slice_discussions_reply import FakeGitLabAPI, _run_cli
from t_gitlab.bridge_runner import fetch_and_reconcile_job, fetch_pending_reconcile_job


class ReplyNoteIdTests(unittest.TestCase):
    MR_URL = "https://gitlab.corp.internal/platform/task-runner/-/merge_requests/88"

    def test_signed_reply_identity_on_fetch_and_reconcile(self) -> None:
        for pending in (False, True):
            for identity in ("reply-test", "other-op", None):
                with self.subTest(pending=pending, identity=identity), tempfile.TemporaryDirectory() as tmp:
                    store = StateStore(tmp)
                    op, job = "reply-test", "b" * 32
                    record = store.upsert_operation(op, {"command": "reply", "op_id": op, "status": "unknown",
                        "params": {"url": self.MR_URL, "discussion_id": "discussion"}})
                    receipt = {"command": "reply", "ok": True, "verified": True, "note_id": 777,
                        "mr_url": self.MR_URL, "discussion_id": "discussion"}
                    if identity is not None:
                        receipt["op_id"] = identity
                    payload = {"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}
                    args = {"cfg": {"queue_dir": tmp, "wait": 1, "poll": 1}, "store": store, "key": b"test"}
                    with mock.patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=payload):
                        if pending:
                            result, code = fetch_pending_reconcile_job(rec_job_id=job, op_record=record, **args)
                        else:
                            result, code = fetch_and_reconcile_job(job_id=job, op_id=op, **args)
                    self.assertEqual(code, EXIT_UNKNOWN_MUTATION if identity == "other-op" else 0)
                    self.assertEqual(store.get_operation(op)["status"], "unknown" if identity == "other-op" else "completed")
                    self.assertEqual(result.get("op_id"), op)

    def test_plan_and_write_receipts_are_bound_to_the_requested_operation(self) -> None:
        for pending in (False, True):
            for requested_plan, received_plan, iid, expected in (
                (False, True, 88, EXIT_UNKNOWN_MUTATION), (False, True, 89, EXIT_UNKNOWN_MUTATION),
                (True, True, 88, 0), (True, True, 89, EXIT_UNKNOWN_MUTATION),
                (True, False, 88, EXIT_UNKNOWN_MUTATION),
                (False, False, None, EXIT_UNKNOWN_MUTATION), (True, True, None, EXIT_UNKNOWN_MUTATION),
            ):
                with self.subTest(pending=pending, request=requested_plan, plan=received_plan, iid=iid), tempfile.TemporaryDirectory() as tmp:
                    store = StateStore(tmp)
                    job, op = "b" * 32, "reply-test"
                    record = store.upsert_operation(op, {
                        "command": "reply", "op_id": op, "status": "unknown",
                        "params": {"url": self.MR_URL, "plan": requested_plan, "discussion_id": "discussion"},
                    })
                    receipt = {"schema": "t-gitlab/1", "command": "reply", "ok": True, "discussion_id": "discussion"}
                    if iid is not None:
                        receipt["mr_url"] = self.MR_URL.replace("/88", f"/{iid}")
                    receipt.update({"planned": True} if received_plan else {"verified": True, "note_id": 777})
                    payload = {"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}
                    args = {"cfg": {"queue_dir": tmp, "wait": 1, "poll": 1}, "store": store, "key": b"test"}
                    with mock.patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=payload):
                        if pending:
                            result, code = fetch_pending_reconcile_job(rec_job_id=job, op_record=record, **args)
                        else:
                            result, code = fetch_and_reconcile_job(job_id=job, op_id=op, **args)
                    self.assertEqual(code, expected)
                    self.assertNotIn("note_url", result)
                    self.assertEqual(store.get_operation(op)["status"], "unknown" if expected else "completed")

    def test_pending_reply_receipt_must_match_saved_mr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            job = "a" * 32
            op = "pending-reply"
            record = store.upsert_operation(op, {
                "command": "reply", "status": "unknown", "op_id": op,
                "params": {"url": self.MR_URL}, "reconcile_job_id": job,
            })
            receipt = {"schema": "t-gitlab/1", "command": "reply", "ok": True, "verified": True,
                       "mr_url": self.MR_URL.replace("/88", "/89"), "note_id": 777}
            payload = {"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}
            with mock.patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=payload):
                result, code = fetch_pending_reconcile_job(
                    rec_job_id=job, op_record=record, cfg={"queue_dir": tmp, "wait": 1, "poll": 1},
                    store=store, key=b"test",
                )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertNotIn("note_url", result)
            self.assertEqual(store.get_operation(op)["status"], "unknown")

    def test_pending_unknown_reply_keeps_original_resume_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            op = "pending-reply"
            record = store.upsert_operation(op, {
                "command": "reply", "mode": "bridge", "status": "submitting", "params": {"url": self.MR_URL},
            })
            receipt = {"command": "reply", "op_id": op, "ok": False, "applied": None, "exit_code": EXIT_UNKNOWN_MUTATION}
            envelope = {"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}
            with mock.patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=envelope):
                result, code = fetch_pending_reconcile_job(
                    rec_job_id="b" * 32, op_record=record, cfg={"queue_dir": tmp, "wait": 1, "poll": 1}, store=store, key=b"test",
                )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["status"], "unknown")
            self.assertIsNone(result["applied"])
            self.assertEqual(result["next_actions"][0]["args"], {"op_id": op})

    def test_completed_legacy_reply_replays_without_gitlab_calls(self) -> None:
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--op-id", "old-reply", "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")]
            reply = ["reply", "--url", self.MR_URL, "--discussion-id", "disc-bot-1", "--body", "done"]
            code, result = _run_cli(reply + common, client)
            self.assertEqual(code, 0)
            del result["note_url"]
            StateStore(tmp).upsert_operation("old-reply", {"result": result})
            previous_calls = len(fake.calls)
            for args in (["resume"], reply):
                code, replay = _run_cli(args + common, client)
                self.assertEqual(code, 0)
                self.assertEqual(replay["note_url"], f"{self.MR_URL}#note_901")
                self.assertEqual(len(fake.calls), previous_calls)

    def test_invalid_legacy_reply_status_and_resume_do_not_post_again(self) -> None:
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--op-id", "old-invalid", "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")]
            reply = ["reply", "--url", self.MR_URL, "--discussion-id", "disc-bot-1", "--body", "done"]
            code, result = _run_cli(reply + common, client)
            self.assertEqual(code, 0)
            result["note_id"] = True
            StateStore(tmp).upsert_operation("old-invalid", {"result": result})
            code, status = _run_cli(["status"] + common, client)
            self.assertNotEqual(code, 0)
            self.assertEqual(status["operation"]["status"], "unknown")
            posts = sum(1 for call in fake.calls if "POST" in str(call))
            code, resumed = _run_cli(["resume"] + common, client)
            self.assertTrue(code != 0 or resumed.get("verified"))
            self.assertEqual(sum(1 for call in fake.calls if "POST" in str(call)), posts)

    def test_legacy_reconciled_result_requires_its_post_acknowledgement(self) -> None:
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--op-id", "old-reconciled", "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")]
            reply = ["reply", "--url", self.MR_URL, "--discussion-id", "disc-bot-1", "--body", "same"]
            code, result = _run_cli(reply + common, client)
            self.assertEqual(code, 0)
            store = StateStore(tmp)
            record = store.get_operation("old-reconciled")
            pre = dict(record["pre_write"])
            del pre["acknowledged_note_id"]
            result.pop("acknowledged_note_id", None)
            store.upsert_operation("old-reconciled", {"pre_write": pre, "result": {**result, "reconciled": True}})
            for args in (["resume"], reply):
                code, output = _run_cli(args + common, client)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
                self.assertNotIn("note_url", output)
            self.assertEqual(sum(call["method"] == "POST" for call in fake.calls), 1)
    def test_malformed_completed_reply_never_posts_twice(self) -> None:
        for saved in (None, "broken", 42, [], {"note_id": True}):
            with self.subTest(saved=saved), tempfile.TemporaryDirectory() as tmp:
                fake = FakeGitLabAPI()
                client = GitLabClient(runner=fake)
                common = ["--op-id", "malformed", "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")]
                reply = ["reply", "--url", self.MR_URL, "--discussion-id", "disc-bot-1", "--body", "done"]
                self.assertEqual(_run_cli(reply + common, client)[0], 0)
                store = StateStore(tmp)
                for action in (["status"], ["resume"], reply):
                    store.upsert_operation("malformed", {"status": "completed", "result": saved})
                    code, result = _run_cli(action + common, client)
                    if action == ["status"]:
                        self.assertEqual(result["operation"]["status"], "unknown")
                self.assertEqual(sum(1 for call in fake.calls if "POST" in str(call)), 1)

    def test_bridge_invalid_completed_reply_reconciles(self) -> None:
        from t_gitlab.bridge_runner import execute_via_bridge
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            params = {"url": self.MR_URL, "discussion_id": "discussion", "body": "done"}
            store.upsert_operation("bridge-reply", {"command": "reply", "params": params, "status": "completed", "result": {"note_id": True}})
            with mock.patch("t_gitlab.bridge_runner._load_key_checked", return_value=b"key"), mock.patch(
                "t_gitlab.bridge_runner.reconcile_via_bridge", return_value=({"ok": False}, EXIT_UNKNOWN_MUTATION)
            ) as reconcile:
                _, code = execute_via_bridge(command="reply", params=params, cfg={"queue_dir": tmp}, store=store, op_id="bridge-reply")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            reconcile.assert_called_once()

    def test_matching_reply_without_note_id_remains_unknown(self) -> None:
        client = mock.Mock(spec=GitLabClient)
        actor = {"username": "agent-bot"}
        for id_fields in ({}, {"id": []}, {"id": True}):
            with self.subTest(id_fields=id_fields):
                client.get.side_effect = [actor, {"id": "discussion", "notes": [{**id_fields, "author": actor, "body": "done"}]}]
                result, code = reconcile_mutation_readback(client, {
                    "command": "reply", "op_id": "interrupted",
                    "params": {"url": self.MR_URL, "discussion_id": "discussion", "body": "done"},
                    "pre_write": {"actor": "agent-bot", "existing_note_ids": [100]},
                })
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
                self.assertFalse(result.get("verified"))
                self.assertNotIn("note_url", result)

    def test_reply_requires_valid_post_and_readback_ids(self) -> None:
        actor = {"username": "agent-bot"}
        for posted, observed in ((True, True), (0, 0), ("abc", "abc"), (1, True), (1, 1.0)):
            with self.subTest(posted=posted, observed=observed):
                client = mock.Mock(spec=GitLabClient)
                client.post.return_value = {"id": posted}
                client.get.side_effect = [actor, {"id": "discussion", "notes": [{"id": 100}]}, {
                    "id": "discussion", "notes": [{"id": observed, "author": actor, "body": "done"}],
                }]
                with self.assertRaises(TGitlabError) as raised:
                    reply_discussion(client, mr_url=self.MR_URL, discussion_id="discussion", body="done")
                self.assertEqual(raised.exception.exit_code, EXIT_UNKNOWN_MUTATION)
