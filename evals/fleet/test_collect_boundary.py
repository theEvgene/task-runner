import hashlib
import json
import unittest

import collect


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def response_call(call_id, arguments):
    return {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec_command",
        "call_id": call_id, "arguments": json.dumps({"cmd": arguments})}}


def response_output(call_id, output):
    return {"type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": output}}


def collect_lines(lines):
    return collect.collect_text("\n".join(map(json.dumps, lines)))


class CollectBoundary(unittest.TestCase):
    def test_empty_session_meta_clears_context_and_pending_calls(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("c", "t-jira --compact"),
            {"type": "session_meta", "payload": {}},
            response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_empty_thread_started_clears_context_and_pending_calls(self):
        lines = [
            {"type": "thread.started", "thread_id": "session-a"},
            response_call("c", "t-jira --compact"),
            {"type": "thread.started"},
            response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_no_findings_label_is_not_positive_evidence(self):
        lines = [
            {"source": "review", "session": "reviewer-a", "type": "no_findings",
             "message": "No findings; --compact handled"},
            {"source": "review", "session": "reviewer-a", "type": "review_no_findings",
             "comment": "no findings reported"},
            {"source": "review", "session": "reviewer-a", "type": "review_finding",
             "comment": "t-jira --compact unsupported"},
        ]
        self.assertEqual(collect_lines(lines), [{
            "session": digest("reviewer-a"), "kind": "jira-compact", "source": "review",
            "critical": False, "regression": False,
        }])


if __name__ == "__main__":
    unittest.main()
