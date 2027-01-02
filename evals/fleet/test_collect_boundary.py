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

    def test_boundaries_flush_valid_pairs_across_multiple_sessions_in_order(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("a", "t-jira --compact"),
            response_output("a", "Process exited with code 2\nOutput:\nunknown --compact"),
            {"type": "thread.started", "thread_id": "session-b"},
            response_call("b", "t-lan run --timeout-seconds 5"),
            response_output("b", "Exit code: 1\nOutput:\ntimed out"),
            {"type": "session_meta", "payload": {"id": "session-c"}},
            response_call("c", "t-lan missing"),
            response_output("c", "Exit code: 1\nOutput:\nUnknown command: missing"),
        ]
        self.assertEqual(collect_lines(lines), [
            {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("session-b"), "kind": "lan-timeout", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("session-c"), "kind": "missing-command", "source": "codex",
             "critical": False, "regression": False},
        ])

    def test_empty_boundaries_keep_completed_pairs(self):
        for boundary in ({"type": "session_meta", "payload": {}}, {"type": "thread.started"}):
            lines = [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                response_call("a", "t-jira --compact"),
                response_output("a", "Process exited with code 2\nOutput:\nunknown --compact"),
                boundary,
            ]
            self.assertEqual(collect_lines(lines), [
                {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
                 "critical": False, "regression": False},
            ])

    def test_pending_calls_do_not_cross_boundaries(self):
        boundaries = (
            {"type": "session_meta", "payload": {}},
            {"type": "thread.started"},
            {"type": "session_meta", "payload": {"id": "session-b"}},
        )
        for boundary in boundaries:
            lines = [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                response_call("c", "t-jira --compact"),
                boundary,
                {**response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
                 "session_id": "session-a"},
            ]
            self.assertEqual(collect_lines(lines), [])

    def test_explicit_classified_events_keep_specific_labels(self):
        lines = [
            {"source": "review", "session": "s-kind", "type": "correction",
             "failure_kind": "lan-timeout", "message": "plain text"},
            {"source": "review", "session": "s-kind", "type": "correction",
             "kind": "jira-compact", "message": "plain text"},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(lines)],
                         ["lan-timeout", "jira-compact"])

    def test_unrelated_compact_and_plain_timeouts_stay_generic(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-n"}},
            response_call("curl", "curl https://example.invalid"),
            response_output("curl", "Process exited with code 28\nOutput:\noperation timed out"),
            response_call("json", "python json_tool.py --compact"),
            response_output("json", "Process exited with code 2\nOutput:\nunknown flag --compact"),
            response_call("lan-runtime", "t-lan status --wait 5"),
            response_output("lan-runtime", "Exit code: 1\nOutput:\ntimed out after 5s"),
            response_call("lan-flag", "t-lan run --timeout-seconds 5"),
            response_output("lan-flag", "Exit code: 1\nOutput:\ntimed out after 5s"),
            {"source": "review", "session": "session-n", "type": "review_finding",
             "comment": "JSON --compact failure"},
            {"source": "review", "session": "session-n", "type": "correction",
             "kind": "timeout", "text": "operation timed out"},
            {"source": "review", "session": "session-n", "type": "correction",
             "kind": "jira", "text": "Jira issue was updated"},
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows],
                         ["generic", "generic", "generic", "lan-timeout",
                          "generic", "generic", "generic"])
        self.assertEqual([row["source"] for row in rows],
                         ["codex", "codex", "codex", "codex", "review", "review", "review"])
        self.assertTrue(all(row["session"] == digest("session-n") for row in rows))

    def test_explicit_no_findings_and_success_override_feedback_and_labels(self):
        lines = [
            {"source": "review", "session": "rev", "type": "no_findings",
             "feedback": "No findings. curl timed out --compact"},
            {"source": "review", "session": "rev", "type": "review_no_findings",
             "feedback": "No findings", "failure_kind": "jira-compact"},
            {"source": "user", "session": "user-s", "type": "correction",
             "status": "success", "feedback": "failed --compact",
             "failure_kind": "lan-timeout"},
            {"source": "user", "session": "user-s", "type": "success",
             "failure_kind": "jira-compact", "feedback": "No findings"},
            {"source": "review", "session": "rev", "feedback": "Something to consider"},
            {"source": "review", "session": "rev", "type": "feedback", "feedback": "Looks good"},
            {"source": "review", "session": "rev", "type": "correction",
             "labels": ["no-findings"], "feedback": "curl timed out --compact",
             "failure_kind": "lan-timeout"},
            {"source": "user", "session": "user-s", "type": "correction",
             "labels": ["success"], "feedback": "failed --compact",
             "failure_kind": "jira-compact"},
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
