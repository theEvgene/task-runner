import hashlib
import json
import unittest

import collect


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def row(session, kind):
    return {
        "session": digest(session), "kind": kind, "source": "codex",
        "critical": False, "regression": False,
    }


def response_call(call_id, command):
    return {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec_command",
        "call_id": call_id, "arguments": json.dumps({"cmd": command})}}


def response_output(call_id, output):
    return {"type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": output}}


def item_completed(thread_id, item_id, exit_code, stdout=""):
    return {"type": "item.completed", "thread_id": thread_id, "item": {
        "type": "CommandExecution", "id": item_id, "command": "echo hello",
        "status": "failed", "exit_code": exit_code, "stdout": stdout}}


class LocalContext(unittest.TestCase):
    def test_individual_sessions_remain_local_to_their_records(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            {**response_call("cross", "t-jira --compact"), "session_id": "session-b"},
            {"type": "item.started", "thread_id": "session-b", "item": {
                "type": "CommandExecution", "id": "b-start", "command": "echo start",
                "status": "in_progress"}},
            response_output("cross", "Process exited with code 2\nOutput:\nunknown --compact"),
            response_call("a-positive", "t-lan missing"),
            item_completed("session-b", "b-ok", 0),
            response_output("a-positive", "Exit code: 1\nOutput:\nUnknown command: missing"),
            item_completed("session-b", "b-fail", 1, "Unknown command: x"),
            response_call("a-after", "python fail.py"),
            response_output("a-after", "Exit code: 1\nOutput:\nboom"),
        ]
        self.assertEqual(collect.collect_text("\n".join(map(json.dumps, lines))), [
            row("session-a", "missing-command"),
            row("session-b", "missing-command"),
            row("session-a", "generic"),
        ])

    def test_mixed_session_boundaries_set_inherited_context(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("a", "t-jira --compact"),
            item_completed("session-b", "b-fail", 1, "Unknown command: x"),
            response_output("a", "Process exited with code 2\nOutput:\nunknown --compact"),
            {"type": "thread.started", "thread_id": "session-c"},
            response_call("c", "t-lan run --timeout-seconds 5"),
            response_output("c", "Exit code: 1\nOutput:\ntimed out"),
            {"type": "session_meta", "payload": {"id": "session-d"}},
            response_call("d", "t-lan missing"),
            response_output("d", "Exit code: 1\nOutput:\nUnknown command: missing"),
        ]
        self.assertEqual(collect.collect_text("\n".join(map(json.dumps, lines))), [
            row("session-b", "missing-command"),
            row("session-a", "jira-compact"),
            row("session-c", "lan-timeout"),
            row("session-d", "missing-command"),
        ])


if __name__ == "__main__":
    unittest.main()
