import hashlib
import json
import unittest

import collect
import command_match
import inner


MCP_FORMS = ("McpToolCall", "mcp_tool_call", "mcp-tool-call", "MCP_TOOL_CALL")
COMMAND_FORMS = ("CommandExecution", "command_execution", "command-execution", "COMMAND_EXECUTION")
NON_TOOL_FORMS = ("AgentMessage", "agent_message", "agent-message", "AGENT_MESSAGE")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def result_payload(text):
    return {"content": [{"type": "text", "text": text}], "isError": True}


def mcp_item(item_id, item_type, stdout, result_text, exit_code=None):
    item = {
        "type": item_type, "id": item_id, "status": "failed",
        "stdout": stdout, "result": result_payload(result_text),
    }
    if exit_code is not None:
        item["exit_code"] = exit_code
    return item


def command_item(item_id, item_type, stdout, result_text, exit_code=1):
    item = {
        "type": item_type, "id": item_id, "command": "echo hello",
        "status": "failed", "stdout": stdout, "result": result_payload(result_text),
    }
    if exit_code is not None:
        item["exit_code"] = exit_code
    return item


def completed(item, thread_id="s-types"):
    return {"type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": thread_id, "item": item}}


def collect_lines(records):
    return collect.collect_text("\n".join(map(json.dumps, records)))


def assert_rows(test, rows, kinds):
    test.assertEqual(rows, [
        {"session": digest("s-types"), "kind": kind, "source": "codex",
         "critical": False, "regression": False}
        for kind in kinds
    ])


class ItemTypeNormalization(unittest.TestCase):
    def test_shared_normalization_and_item_output_fields(self):
        for form in MCP_FORMS:
            self.assertEqual(command_match.normalize_item_type(form), "mcptoolcall")
            self.assertEqual(collect._normalize_item_type(form), "mcptoolcall")
            self.assertEqual(
                list(command_match.item_outputs(
                    {"type": form, "stdout": "stdout text", "result": "result text"})),
                ["result text"])
        for form in COMMAND_FORMS:
            self.assertEqual(command_match.normalize_item_type(form), "commandexecution")
            self.assertEqual(collect._normalize_item_type(form), "commandexecution")
            self.assertEqual(
                list(command_match.item_outputs(
                    {"type": form, "stdout": "stdout text", "result": "result text"})),
                ["stdout text"])
        self.assertEqual(command_match.normalize_item_type(" mcp__tool--call "), "mcptoolcall")
        self.assertEqual(command_match.normalize_item_type("Command.Execution"), "commandexecution")

    def test_inner_conflicting_stdout_and_result_matrix(self):
        items = []
        expected = []
        index = 0
        for form in MCP_FORMS:
            index += 1
            items.append(mcp_item(
                f"mcp-stdout-missing-{index}", form,
                "Unknown command: from stdout", "other failure"))
            expected.append("generic")
            index += 1
            items.append(mcp_item(
                f"mcp-result-missing-{index}", form,
                "other failure", "Unknown command: from result"))
            expected.append("missing-command")
        for form in COMMAND_FORMS:
            index += 1
            items.append(command_item(
                f"cmd-stdout-missing-{index}", form,
                "Unknown command: from stdout", "other failure"))
            expected.append("missing-command")
            index += 1
            items.append(command_item(
                f"cmd-result-missing-{index}", form,
                "other failure", "Unknown command: from result"))
            expected.append("generic")
        rows = inner.project_text("\n".join(map(json.dumps, [completed(i) for i in items])))
        assert_rows(self, rows, expected)

    def test_collect_item_conflicting_stdout_and_result_matrix(self):
        records = [{"type": "session_meta", "payload": {"id": "s-types"}}]
        expected = []
        index = 0
        for form in MCP_FORMS:
            index += 1
            records.append({"type": "item.completed", "item": mcp_item(
                f"mcp-stdout-missing-{index}", form,
                "Unknown command: from stdout", "other failure", exit_code=1)})
            expected.append("generic")
            index += 1
            records.append({"type": "item.completed", "item": mcp_item(
                f"mcp-result-missing-{index}", form,
                "other failure", "Unknown command: from result", exit_code=1)})
            expected.append("missing-command")
        for form in COMMAND_FORMS:
            index += 1
            records.append({"type": "item.completed", "item": command_item(
                f"cmd-stdout-missing-{index}", form,
                "Unknown command: from stdout", "other failure")})
            expected.append("missing-command")
            index += 1
            records.append({"type": "item.completed", "item": command_item(
                f"cmd-result-missing-{index}", form,
                "other failure", "Unknown command: from result")})
            expected.append("generic")
        assert_rows(self, collect_lines(records), expected)

    def test_collect_mcp_exit_fields_follow_mcp_result_across_forms(self):
        records = [{"type": "session_meta", "payload": {"id": "s-types"}}]
        for index, form in enumerate(MCP_FORMS):
            records.append({"type": "item.completed", "item": mcp_item(
                f"mcp-stray-exit-{index}", form,
                "Exit code: 1\nUnknown command: from stdout", "other failure")})
        assert_rows(self, collect_lines(records), [])
        records = [{"type": "session_meta", "payload": {"id": "s-types"}}]
        for index, form in enumerate(MCP_FORMS):
            records.append({"type": "item.completed", "item": mcp_item(
                f"mcp-result-exit-{index}", form,
                "other failure", "Exit code: 1\nUnknown command: from result")})
        assert_rows(self, collect_lines(records), ["missing-command"] * len(MCP_FORMS))

    def test_collect_command_exit_fields_follow_stdout_across_forms(self):
        records = [{"type": "session_meta", "payload": {"id": "s-types"}}]
        expected = []
        for index, form in enumerate(COMMAND_FORMS):
            records.append({"type": "item.completed", "item": command_item(
                f"cmd-stdout-exit-{index}", form,
                "Exit code: 1\nUnknown command: from stdout", "other failure",
                exit_code=None)})
            expected.append("missing-command")
        for index, form in enumerate(COMMAND_FORMS):
            records.append({"type": "item.completed", "item": command_item(
                f"cmd-result-exit-{index}", form,
                "other failure", "Exit code: 1\nUnknown command: from result",
                exit_code=None)})
        assert_rows(self, collect_lines(records), expected)

    def test_non_tool_item_type_forms_are_ignored(self):
        records = [{"type": "session_meta", "payload": {"id": "s-types"}}]
        for index, form in enumerate(NON_TOOL_FORMS):
            records.append({"type": "item.completed", "item": {
                "type": form, "id": f"non-tool-{index}", "exit_code": 1,
                "stdout": "Unknown command: from stdout"}})
        self.assertEqual(collect_lines(records), [])


if __name__ == "__main__":
    unittest.main()
