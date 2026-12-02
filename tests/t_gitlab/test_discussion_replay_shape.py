import unittest
from argparse import Namespace
from contextlib import nullcontext
from unittest.mock import Mock

from t_gitlab.cli_exec import execute_local
from t_gitlab.state import compute_op_request_digest, operation_matches_request


class DiscussionReplayShapeTest(unittest.TestCase):
    def test_cross_mode_incomplete_result_keeps_exit(self):
        params = {"url": "https://example.test/a", "discussion_id": "123"}
        store = Mock()
        store.operation_lock.return_value = nullcontext()
        store.get_operation.return_value = {"command": "discussions", "params": params,
            "result": {"ok": False}, "result_summary": {"exit_code": 6}}
        result, code = execute_local("discussions", params, Mock(),
            Namespace(chunk_dir=None, op_id="test"), store, "test", "local")
        self.assertFalse(result["ok"])
        self.assertEqual(code, 6)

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
