import hashlib
import json
import unittest

import collect
import inner


_MISSING = object()


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def response_call(call_id, command, **extra):
    payload = {
        "type": "function_call", "name": "exec_command", "call_id": call_id,
        "arguments": json.dumps({"cmd": command}),
    }
    payload.update(extra)
    return {"type": "response_item", "payload": payload}


def response_output(call_id, output=_MISSING, **extra):
    payload = {"type": "function_call_output", "call_id": call_id}
    if output is not _MISSING:
        payload["output"] = output
    payload.update(extra)
    return {"type": "response_item", "payload": payload}


def collect_lines(lines):
    return collect.collect_text("\n".join(map(json.dumps, lines)))


def command_item(item_id, command, output, exit_code=None, **extra):
    item = {
        "type": "CommandExecution", "id": item_id, "command": command,
        "status": "failed" if exit_code else "completed",
        "stdout": output, "stderr": "", "aggregated_output": output,
        "formatted_output": output,
    }
    if exit_code is not None:
        item["exit_code"] = exit_code
    item.update(extra)
    return item


def mcp_item(item_id, status="failed", result_text="", **extra):
    item = {
        "type": "McpToolCall", "id": item_id, "server": "t-jira", "tool": "read",
        "arguments": {"path": "C:\\work"},
        "status": status,
        "result": {
            "content": [{"type": "text", "text": result_text}],
            "isError": status != "completed",
            "_meta": {},
        },
    }
    item.update(extra)
    return item


def completed(item, thread_id="s-inner"):
    return {"type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": thread_id, "item": item}}


class OutputOrigin(unittest.TestCase):
    def test_paired_exit_and_diagnostics_only_from_real_output(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "s-pair"}},
            response_call("missing-exit", "echo hello"),
            response_output("missing-exit",
                            arguments=json.dumps({"cmd": "echo Exit code: 1"})),
            response_call("missing-call-exit", "echo Exit code: 1"),
            response_output("missing-call-exit"),
            response_call("empty-exit", "echo hello"),
            response_output("empty-exit", "",
                            metadata={"message": "Exit code: 1"}),
            response_call("meta-diag", "echo hello"),
            response_output(
                "meta-diag", "Exit code: 1\nOutput:\nfailed",
                arguments=json.dumps({"cmd": "echo unknown command"}),
                metadata={"message": "Unknown command: meta"}),
            response_call("quoted-call", 'echo "unknown command"'),
            response_output("quoted-call", "Exit code: 1\nOutput:\nfailed"),
            response_call("call-args-meta", "echo hello",
                          arguments=json.dumps({"cmd": "echo unknown command"})),
            response_output("call-args-meta", "Exit code: 1\nOutput:\nfailed"),
            response_call("quoted-command", 'echo "Unknown command: nope"'),
            response_output("quoted-command", "Exit code: 2\nOutput:\nfailed"),
            response_call("true-missing", "echo hello"),
            response_output("true-missing",
                            "Exit code: 127\nOutput:\nUnknown command: nope"),
            response_call("success-meta", "echo hello"),
            response_output(
                "success-meta", "Exit code: 0\nOutput:\nfailed",
                arguments=json.dumps({"cmd": "echo unknown command"}),
                metadata={"message": "Unknown command: meta"}),
            response_call("mixed-meta", "echo hello"),
            response_output(
                "mixed-meta", "Exit code: 1\nOutput:\nfailed",
                command="t-jira --compact",
                cmd=["t-lan", "run", "--timeout-seconds", "5"],
                failure_kind="jira-compact",
                result={"command": "t-jira --compact"}),
            response_call("positive-jira", "t-jira --compact"),
            response_output(
                "positive-jira", "Exit code: 1\nOutput:\nfailed",
                command="t-lan run --timeout-seconds 5",
                failure_kind="lan-timeout"),
            response_call("positive-lan", "t-lan run --timeout-seconds 5"),
            response_output(
                "positive-lan", "Exit code: 1\nOutput:\ntimed out",
                arguments=json.dumps({"cmd": "t-jira --compact"})),
            response_call("explicit-label", "echo hello", failure_kind="lan-timeout"),
            response_output(
                "explicit-label", "Exit code: 1\nOutput:\nfailed",
                failure_kind="jira-compact"),
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows], [
            "generic", "generic", "generic", "generic", "missing-command",
            "generic", "jira-compact", "lan-timeout", "lan-timeout",
        ])
        self.assertTrue(all(row["session"] == digest("s-pair") for row in rows))

    def test_inner_exit_and_diagnostics_only_from_real_output(self):
        lines = [
            completed(command_item(
                "missing-exit", "echo hello", "", None,
                arguments=json.dumps({"cmd": "echo Exit code: 1"}),
                result={"message": "Exit code: 1"})),
            completed(command_item(
                "missing-output-exit-text", "echo hello", "Exit code: 1", None)),
            completed(command_item(
                "args-diag", "echo hello", "boom", 1,
                arguments=json.dumps({"cmd": "echo unknown command"}))),
            completed(command_item(
                "quoted-command", 'echo "unknown command"', "boom", 1)),
            completed(command_item(
                "true-missing", "echo hello", "Unknown command: nope", 2)),
            completed(command_item(
                "success-meta", "echo hello", "Unknown command: ignored", 0,
                arguments=json.dumps({"cmd": "echo unknown command"}),
                metadata={"message": "Unknown command: meta"})),
            completed(command_item(
                "mixed-meta", "echo hello", "boom", 1,
                arguments=json.dumps({"cmd": "echo unknown command"}),
                metadata={"message": "Unknown command: meta"},
                result={"message": "Unknown command: result",
                        "command": "t-jira --compact"})),
            completed(command_item(
                "positive-jira", ["t-jira", "read-fields", "--compact"],
                "unknown --compact", 2,
                metadata={"command": "t-lan run --timeout-seconds 5"})),
            completed(command_item(
                "positive-lan", ["t-lan", "run", "--timeout-seconds", "5"],
                "timed out", 1,
                result={"command": "t-jira --compact"})),
            completed(command_item(
                "explicit-label", "echo hello", "boom", 1,
                failure_kind="lan-timeout")),
            completed(mcp_item(
                "mcp-meta", result_text="boom",
                arguments={"cmd": "echo unknown command"},
                result={
                    "content": [{"type": "text", "text": "boom"}],
                    "isError": True,
                    "_meta": {"message": "Unknown command: meta",
                              "command": "t-jira --compact"},
                })),
            completed(mcp_item(
                "mcp-missing", result_text="unknown command: diag")),
            completed(mcp_item(
                "mcp-ok", status="completed",
                result_text="Unknown command: ignored")),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            {"session": digest("s-inner"), "kind": kind, "source": "codex",
             "critical": False, "regression": False}
            for kind in (
                "generic", "generic", "missing-command", "generic",
                "jira-compact", "lan-timeout", "lan-timeout",
                "generic", "missing-command",
            )
        ])

    def test_collect_item_path_matches_inner_output_rules(self):
        items = [
            command_item(
                "missing-exit", "echo hello", "", None,
                arguments=json.dumps({"cmd": "echo Exit code: 1"}),
                result={"message": "Exit code: 1"}),
            command_item(
                "args-diag", "echo hello", "boom", 1,
                arguments=json.dumps({"cmd": "echo unknown command"})),
            command_item(
                "quoted-command", 'echo "unknown command"', "boom", 1),
            command_item(
                "true-missing", "echo hello", "Unknown command: nope", 2),
            command_item(
                "mixed-meta", "echo hello", "boom", 1,
                arguments=json.dumps({"cmd": "echo unknown command"}),
                metadata={"message": "Unknown command: meta"},
                result={"message": "Unknown command: result",
                        "command": "t-jira --compact"}),
            command_item(
                "positive-jira", "t-jira --compact", "failed", 1,
                result={"command": "t-lan run --timeout-seconds 5"}),
            command_item(
                "positive-lan", "t-lan run --timeout-seconds 5", "timed out", 1,
                metadata={"command": "t-jira --compact"}),
            command_item(
                "success-meta", "echo hello", "Unknown command: ignored", 0,
                arguments=json.dumps({"cmd": "echo unknown command"})),
        ]
        records = [{"type": "session_meta", "payload": {"id": "s-item"}}]
        records.extend({"type": "item.completed", "item": item} for item in items)
        rows = collect_lines(records)
        self.assertEqual([row["kind"] for row in rows], [
            "generic", "generic", "missing-command", "generic",
            "jira-compact", "lan-timeout",
        ])
        self.assertTrue(all(row["session"] == digest("s-item") for row in rows))


if __name__ == "__main__":
    unittest.main()
