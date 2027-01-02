import hashlib
import json
import unittest

import collect
import inner


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def response_call(call_id, command):
    return {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec_command", "call_id": call_id,
        "arguments": json.dumps({"cmd": command})}}


def response_output(call_id, output, **payload_extra):
    payload = {"type": "function_call_output", "call_id": call_id, "output": output}
    payload.update(payload_extra)
    return {"type": "response_item", "payload": payload}


def collect_lines(lines):
    return collect.collect_text("\n".join(map(json.dumps, lines)))


def completed(item, thread_id="s-fields"):
    return {"type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": thread_id, "item": item}}


def command_item(item_id, output, exit_code=1, **extra):
    item = {
        "type": "CommandExecution", "id": item_id, "command": "echo hello",
        "status": "failed" if exit_code else "completed", "exit_code": exit_code,
        "stdout": output, "stderr": "", "aggregated_output": output,
        "formatted_output": output,
    }
    item.update(extra)
    return item


def mcp_item(item_id, result, status="failed", **extra):
    item = {
        "type": "McpToolCall", "id": item_id, "status": status,
        "arguments": {"path": "C:\\work"}, "result": result,
    }
    item.update(extra)
    return item


STRAY = {
    "arguments": json.dumps({"message": "unknown command", "cmd": "echo Exit code: 1"}),
    "metadata": {"message": "Unknown command: meta", "exit": "Exit code: 1"},
    "meta": {"nested": {"deeper": [{"text": "Unknown command: deep"}]}},
    "_meta": {"command": "t-jira --compact", "message": "Exit code: 2"},
    "command": "t-jira --compact",
    "cmd": ["t-lan", "run", "--timeout-seconds", "5"],
    "result": {"stdout": "Exit code: 1\nUnknown command: result"},
    "extra": {"stdout": "Exit code: 2", "Output": "Unknown command: extra"},
    "payload": {"deep": {"stdout": "Exit code: 1\nUnknown command: payload"}},
}


class PairedOutputFields(unittest.TestCase):
    def test_output_arguments_json_cannot_change_kind(self):
        rows = collect_lines([
            {"type": "session_meta", "payload": {"id": "s"}},
            response_call("failed-arg", "echo hello"),
            response_output("failed-arg",
                            {"stdout": "Exit code: 1",
                             "arguments": json.dumps({"message": "failed"})}),
            response_call("unknown-arg", "echo hello"),
            response_output("unknown-arg",
                            {"stdout": "Exit code: 1",
                             "arguments": json.dumps({"message": "unknown command"})}),
            response_call("nested-arg", "echo hello"),
            response_output("nested-arg", {
                "stdout": "Exit code: 1\nOutput:\nfailed",
                "arguments": json.dumps({"message": "unknown command"}),
                "metadata": STRAY["metadata"],
                "command": STRAY["command"],
                "result": STRAY["result"],
                "extra": STRAY["extra"],
                "payload": STRAY["payload"],
            }),
        ])
        self.assertEqual([row["kind"] for row in rows], ["generic"] * 3)

    def test_nested_stray_fields_cannot_create_exit_or_kind(self):
        rows = collect_lines([
            {"type": "session_meta", "payload": {"id": "s"}},
            response_call("zero-stray", "echo hello"),
            response_output("zero-stray", {
                "stdout": "Exit code: 0\nOutput:\nfailed",
                "arguments": STRAY["arguments"],
                "metadata": STRAY["metadata"],
                "extra": STRAY["extra"],
            }),
            response_call("empty-stray", "echo hello"),
            response_output("empty-stray", {
                "stdout": "",
                "arguments": STRAY["arguments"],
                "extra": STRAY["extra"],
                "payload": STRAY["payload"],
            }),
            response_call("no-output-stray", "echo hello"),
            response_output("no-output-stray", {
                "arguments": STRAY["arguments"],
                "metadata": STRAY["metadata"],
            }),
        ])
        self.assertEqual(rows, [])

    def test_positive_output_shapes_and_fields(self):
        cases = [
            ("list-strings", ["Exit code: 1", "Output:", "Unknown command: x"]),
            ("list-blocks", [
                {"type": "text", "text": "Exit code: 1"},
                {"type": "output_text", "text": "Unknown command: x"},
            ]),
            ("direct-block", {"type": "input_text", "text": "Exit code: 1\nUnknown command: x"}),
            ("aggregated", {"aggregated_output": "Exit code: 1\nUnknown command: x"}),
            ("output", {"output": "Exit code: 1\nUnknown command: x"}),
            ("stdout", {"stdout": "Exit code: 1\nUnknown command: x"}),
            ("stderr", {"stderr": "Exit code: 1\nUnknown command: x"}),
            ("formatted", {"formatted_output": "Exit code: 1\nUnknown command: x"}),
            ("content", {"content": "Exit code: 1\nUnknown command: x"}),
            ("content-blocks", {"content": [
                {"type": "text", "text": "Exit code: 1\nUnknown command: x"}]}),
        ]
        lines = [{"type": "session_meta", "payload": {"id": "s"}}]
        for name, output in cases:
            lines.append(response_call(name, "echo hello"))
            lines.append(response_output(name, output))
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows], ["missing-command"] * len(cases))

    def test_unsupported_shapes_and_content_types_are_ignored(self):
        rows = collect_lines([
            {"type": "session_meta", "payload": {"id": "s"}},
            response_call("image", "echo hello"),
            response_output("image", {
                "stdout": "Exit code: 1",
                "content": [{"type": "image", "text": "Unknown command: x"}],
            }),
            response_call("bad-text", "echo hello"),
            response_output("bad-text", {
                "stdout": "Exit code: 1",
                "content": [{"type": "text", "text": 7}],
            }),
            response_call("nested-list", "echo hello"),
            response_output("nested-list", {
                "stdout": "Exit code: 1",
                "content": [["Unknown command: x"]],
            }),
            response_call("typed-stray", "echo hello"),
            response_output("typed-stray", {
                "stdout": "Exit code: 1",
                "extra": {"type": "text", "text": "Unknown command: x"},
            }),
        ])
        self.assertEqual([row["kind"] for row in rows], ["generic"] * 4)


class InnerOutputFields(unittest.TestCase):
    def test_inner_ignores_arguments_and_nested_stray_fields(self):
        items = [
            command_item("cmd-stray", "boom", 1, **STRAY),
            command_item("cmd-dict", {
                "stdout": "Exit code: 1\nOutput:\nfailed",
                "arguments": json.dumps({"message": "unknown command"}),
                "metadata": STRAY["metadata"],
            }, 1),
            command_item("cmd-zero-stray", "Exit code: 1\nUnknown command: x", 0, **STRAY),
            command_item("cmd-no-exit-stray", "", None, **STRAY),
            mcp_item("mcp-stray", {
                "content": [{"type": "text", "text": "boom"}],
                "isError": True,
                "_meta": STRAY["_meta"],
                "arguments": json.dumps({"message": "unknown command"}),
                "extra": STRAY["extra"],
            }, arguments={"cmd": "echo unknown command"}),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, [completed(i) for i in items])))
        self.assertEqual(rows, [
            {"session": digest("s-fields"), "kind": "generic", "source": "codex",
             "critical": False, "regression": False}
            for _ in range(3)
        ])

    def test_inner_positive_output_shapes_and_fields(self):
        items = [
            command_item("cmd-str", "Unknown command: x", 1),
            command_item("cmd-blocks", [
                {"type": "text", "text": "Unknown command: x"}], 1),
            command_item("cmd-content", {"content": "Unknown command: x"}, 1),
            command_item("cmd-field", {"stdout": "Unknown command: x"}, 1),
            mcp_item("mcp-content", {
                "content": [{"type": "text", "text": "Unknown command: x"}],
                "isError": True,
            }),
            mcp_item("mcp-string", "Unknown command: x"),
            mcp_item("mcp-list", ["Unknown command: x"]),
            mcp_item("mcp-field", {"output": "Unknown command: x"}),
            mcp_item("mcp-block", {"type": "text", "text": "Unknown command: x"}),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, [completed(i) for i in items])))
        self.assertEqual([row["kind"] for row in rows], ["missing-command"] * len(items))

    def test_inner_unsupported_output_shapes_stay_generic(self):
        items = [
            command_item("cmd-image", {
                "stdout": "boom",
                "content": [{"type": "image", "text": "Unknown command: x"}],
            }, 1),
            command_item("cmd-typed-stray", {
                "stdout": "boom",
                "extra": {"type": "text", "text": "Unknown command: x"},
            }, 1),
            mcp_item("mcp-image", {
                "content": [{"type": "image", "text": "Unknown command: x"}],
                "isError": True,
            }),
            mcp_item("mcp-bad-text", {
                "content": [{"type": "text", "text": {"value": "Unknown command: x"}}],
                "isError": True,
            }),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, [completed(i) for i in items])))
        self.assertEqual([row["kind"] for row in rows], ["generic"] * len(items))


class CollectItemAndEventFields(unittest.TestCase):
    def test_collect_item_path_uses_inner_output_allowlist(self):
        items = [
            command_item("cmd-args", "boom", 1, **STRAY),
            command_item("cmd-dict", {
                "stdout": "boom",
                "arguments": json.dumps({"message": "unknown command"}),
            }, 1),
            command_item("cmd-positive", {"stdout": "Unknown command: x"}, 1),
            command_item("cmd-content", {
                "content": [{"type": "text", "text": "Unknown command: x"}]}, 1),
            command_item("cmd-stray-exit", {
                "stdout": "",
                "arguments": json.dumps({"message": "Exit code: 1"}),
                "result": {"stdout": "Exit code: 1"},
            }, None),
            command_item("cmd-output-exit", {"stdout": "Exit code: 1"}, None),
        ]
        records = [{"type": "session_meta", "payload": {"id": "s"}}]
        records.extend({"type": "item.completed", "item": item} for item in items)
        rows = collect_lines(records)
        self.assertEqual([row["kind"] for row in rows],
                         ["generic", "generic", "missing-command",
                          "missing-command", "generic"])

    def test_non_item_codex_event_uses_output_allowlist(self):
        records = [
            {"type": "session_meta", "payload": {"id": "s"}},
            {"type": "exec_command_end", "source": "codex", "command": "echo hello",
             "stdout": {"stdout": "Exit code: 1",
                        "arguments": json.dumps({"message": "unknown command"})},
             **{k: v for k, v in STRAY.items() if k not in {"result", "command", "cmd"}}},
            {"type": "exec_command_end", "source": "codex", "command": "echo hello",
             "stdout": "Exit code: 1\nOutput:\nfailed",
             "arguments": STRAY["arguments"], "metadata": STRAY["metadata"],
             "extra": STRAY["extra"]},
            {"type": "exec_command_end", "source": "codex", "command": "echo hello",
             "stdout": "Exit code: 1\nUnknown command: x"},
            {"type": "exec_command_end", "source": "codex", "command": "echo hello",
             "stdout": "Exit code: 0\nUnknown command: x",
             "metadata": {"stdout": "Exit code: 2"}},
        ]
        rows = collect_lines(records)
        self.assertEqual([row["kind"] for row in rows],
                         ["generic", "generic", "missing-command"])


if __name__ == "__main__":
    unittest.main()
