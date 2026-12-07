import sys
import unittest
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.cli_exec import execute_local
from t_gitlab.cli_resume import execute_resume
from t_gitlab.bridge_runner import execute_via_bridge
from t_gitlab.models import TGitlabError
from t_gitlab.state import StateStore, compute_op_request_digest, operation_matches_request


class DiscussionReplayShapeTest(unittest.TestCase):
    def test_cross_mode_incomplete_result_keeps_exit(self):
        params = {"url": "https://example.test/a", "discussion_id": "123"}
        store = Mock()
        store.operation_lock.return_value = nullcontext()
        store.get_operation.return_value = {"command": "discussions", "params": params, "mode": "bridge", "status": "failed",
            "result": {"ok": False}, "result_summary": {"exit_code": 6}}
        result, code = execute_local("discussions", params, Mock(),
            Namespace(chunk_dir=None, op_id="test"), store, "test", "local")
        self.assertFalse(result["ok"])
        self.assertEqual(code, 6)
        with patch("t_gitlab.bridge_runner._load_key_checked", return_value=b"fixture"):
            self.assertEqual(execute_via_bridge(command="discussions", params=params, cfg={"queue_dir": "."},
                                                store=store, op_id="test"), (result, code))
        self.assertEqual(execute_resume(op_id="test", args=Namespace(), store=store, active_client=Mock(),
                                        client_override=None, mode="bridge"), (result, code, None))

    def test_legacy_null_selectors_only(self):
        for selector in ({}, {"discussion_id": "123"}, {"note_id": "123"}):
            current = {"url": "https://example.test/a", **selector}
            old = {"url": current["url"], "discussion_id": None, "note_id": None, **selector}
            record = {"command": "discussions", "params": old,
                      "request_digest": compute_op_request_digest("discussions", old)}
            self.assertTrue(operation_matches_request(record, "discussions", current))
            self.assertFalse(operation_matches_request(record, "discussions", {**current, "note_id": "456"}))

    def test_other_commands_do_not_normalize(self):
        record = {"command": "overview", "params": {"note_id": None}}
        self.assertFalse(operation_matches_request(record, "overview", {}))

    def test_integer_note_selector_matches_its_decimal_form_only(self):
        old = {"url": "https://example.test/a", "note_id": 101}
        record = {"command": "discussions", "params": old, "request_digest": compute_op_request_digest("discussions", old)}
        self.assertTrue(operation_matches_request(record, "discussions", {**old, "note_id": "101"}))
        for different in ("102", "0101", True, 101.0):
            self.assertFalse(operation_matches_request(record, "discussions", {**old, "note_id": different}))
        modified = {**record, "params": {**old, "note_id": 102}}
        self.assertFalse(operation_matches_request(modified, "discussions", {**old, "note_id": "102"}))
        client = Mock()
        with TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary))
            store.upsert_operation("binding", {**modified, "status": "completed", "result": {"ok": True}})
            with self.assertRaises(TGitlabError) as error:
                execute_resume(op_id="binding", args=Namespace(), store=store, active_client=client, client_override=client)
            self.assertEqual((error.exception.code, error.exception.exit_code), ("op_id_request_mismatch", 2))
        self.assertEqual(client.mock_calls, [])
