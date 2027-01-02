import copy
import hashlib
import json
import unittest

import collect
import inner


MALFORMED = (
    None, True, False, 0, 1, -1, 1.5, "", "x",
    [], [1], ["text"], {}, {"x": 1},
    {"type": [], "text": "Unknown command: malformed"},
    {"type": {}, "text": "Unknown command: malformed"},
    {"type": [], "text": {}},
    {"content": [{"type": [], "text": "x"}, {"type": {}, "text": "y"}]},
    [{"type": "text", "text": "Unknown command: list"}],
)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def command_item(item_id="good-cmd", thread_id="s-good"):
    return {
        "type": "CommandExecution", "id": item_id, "command": "echo hello",
        "status": "failed", "exit_code": 1, "stdout": "Unknown command: good",
        "stderr": "", "aggregated_output": "Unknown command: good",
        "formatted_output": "",
    }


COLLECT_SENTINEL = {
    "type": "item.completed", "thread_id": "s-good", "item": command_item()}
INNER_SENTINEL = {
    "type": "event_msg", "payload": {
        "type": "item_completed", "thread_id": "s-good",
        "item": command_item("good-sentinel")}}
SENTINEL_ROW = {
    "session": digest("s-good"), "kind": "missing-command", "source": "codex",
    "critical": False, "regression": False,
}

TOP_FIELDS = (
    "type", "thread_id", "source", "role", "kind", "event", "category",
    "schema", "status", "state", "outcome", "result", "verdict", "resolution",
    "failure_kind", "labels", "severity", "priority", "critical", "regression",
    "success", "ok", "no_findings", "noFindings", "blocking", "failed",
    "is_failure", "has_failure", "payload", "metadata", "meta", "item",
    "command", "cmd", "argv", "arguments", "stdout", "stderr",
    "aggregated_output", "output", "content", "exit_code",
)
ITEM_FIELDS = (
    "type", "id", "status", "command", "cmd", "argv", "arguments", "stdout",
    "stderr", "aggregated_output", "output", "result", "content", "exit_code",
    "failure_kind", "labels", "critical", "regression",
)
PAYLOAD_FIELDS = (
    "type", "thread_id", "session", "call_id", "name", "arguments", "output",
    "labels", "failure_kind", "critical", "regression", "metadata", "meta",
)
CORRECTION_FIELDS = TOP_FIELDS + (
    "origin", "actor", "label", "classification", "error", "error_message",
    "failure", "failures", "correction", "corrections", "review_comment",
    "review_comments", "finding", "findings", "issue", "problem", "defect",
    "bug", "message", "text",
)


def item_base():
    return {
        "type": "item.completed", "thread_id": "s-mal", "source": "codex",
        "status": "failed", "failure_kind": "generic", "labels": ["failed"],
        "critical": False, "regression": False, "metadata": {"x": 1}, "meta": {},
        "item": {
            "type": "CommandExecution", "id": "item-1",
            "command": "echo hello", "status": "failed", "exit_code": 1,
            "stdout": "Unknown command: item", "stderr": "",
            "aggregated_output": "Unknown command: item",
            "formatted_output": "", "failure_kind": "generic",
            "critical": False, "regression": False, "labels": ["failed"],
        },
    }


def inner_base():
    return {
        "type": "event_msg", "metadata": {"x": 1}, "meta": {},
        "critical": False, "regression": False, "labels": ["failed"],
        "failure_kind": "generic",
        "payload": {
            "type": "item_completed", "thread_id": "s-mal",
            "critical": False, "regression": False, "labels": ["failed"],
            "failure_kind": "generic", "item": command_item("inner-1", "s-mal"),
        },
    }


def response_base():
    return (
        {"type": "response_item", "thread_id": "s-mal", "metadata": {"x": 1},
         "meta": {}, "critical": False, "regression": False,
         "labels": ["failed"], "failure_kind": "generic",
         "payload": {
             "type": "function_call", "call_id": "call-1",
             "name": "exec_command", "arguments": json.dumps({"cmd": "echo hello"}),
             "metadata": {"x": 1}, "meta": {}, "labels": ["failed"],
             "failure_kind": "generic", "critical": False, "regression": False}},
        {"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "call-1",
            "output": {"stdout": "Exit code: 1\nUnknown command: response"}}},
    )


def correction_base():
    return {
        "type": "review_correction", "source": "review", "session": "s-mal",
        "status": "failed", "failure_kind": "generic", "error": "boom",
        "labels": ["failed"], "critical": False, "regression": False,
        "message": "Unknown command: correction",
        "metadata": {"x": 1}, "meta": {},
    }


def text_of(records):
    return "\n".join(map(json.dumps, records))


class MalformedContent(unittest.TestCase):
    def assert_sentinel(self, rows):
        self.assertIn(SENTINEL_ROW, rows)

    def test_mcp_malformed_content_types_do_not_abort_collect_or_inner(self):
        bad_item = {
            "type": "McpToolCall", "id": "mcp-bad", "status": "failed",
            "exit_code": 1, "arguments": {"path": "C:\\work"},
            "result": {
                "content": [
                    {"type": [], "text": "malformed list type"},
                    {"type": {}, "text": "malformed dict type"},
                    {"type": [], "text": {}},
                ],
                "isError": True,
            },
        }
        collect_records = [
            {"type": "session_meta", "payload": {"id": "s-bad"}},
            {"type": "item.completed", "item": bad_item},
            COLLECT_SENTINEL,
        ]
        self.assert_sentinel(collect.collect_text(text_of(collect_records)))
        inner_records = [
            {"type": "session_meta", "payload": {"id": "s-bad"}},
            {"type": "event_msg", "payload": {
                "type": "item_completed", "thread_id": "s-bad", "item": bad_item}},
            INNER_SENTINEL,
        ]
        self.assert_sentinel(inner.project_text(text_of(inner_records)))

    def test_malformed_content_before_valid_content_block_is_ignored(self):
        bad_item = {
            "type": "McpToolCall", "id": "mcp-mixed", "status": "failed",
            "exit_code": 1,
            "result": {"content": [
                {"type": [], "text": "bad list"},
                {"type": {}, "text": "bad dict"},
                {"type": "text", "text": "Unknown command: valid block"},
            ], "isError": True},
        }
        collect_records = [
            {"type": "session_meta", "payload": {"id": "s-bad"}},
            {"type": "item.completed", "item": bad_item},
            COLLECT_SENTINEL,
        ]
        rows = collect.collect_text(text_of(collect_records))
        self.assert_sentinel(rows)
        self.assertIn({"session": digest("s-bad"), "kind": "missing-command",
                       "source": "codex", "critical": False, "regression": False}, rows)
        inner_records = [
            {"type": "session_meta", "payload": {"id": "s-bad"}},
            {"type": "event_msg", "payload": {
                "type": "item_completed", "thread_id": "s-bad", "item": bad_item}},
            INNER_SENTINEL,
        ]
        rows = inner.project_text(text_of(inner_records))
        self.assert_sentinel(rows)
        self.assertIn({"session": digest("s-bad"), "kind": "missing-command",
                       "source": "codex", "critical": False, "regression": False}, rows)

    def test_unhashable_type_and_malformed_field_matrix_collect(self):
        for field in TOP_FIELDS + tuple("item." + name for name in ITEM_FIELDS):
            for value in MALFORMED:
                record = item_base()
                if field.startswith("item."):
                    record["item"][field[5:]] = value
                else:
                    record[field] = value
                with self.subTest(field=field, value=repr(value)):
                    rows = collect.collect_records([record, COLLECT_SENTINEL])
                    self.assert_sentinel(rows)
        for base_name, base_maker in (
                ("inner", inner_base), ("correction", correction_base)):
            fields = CORRECTION_FIELDS if base_name == "correction" else (
                TOP_FIELDS + tuple("payload." + name for name in PAYLOAD_FIELDS)
                + tuple("payload.item." + name for name in ITEM_FIELDS))
            for field in fields:
                for value in MALFORMED:
                    record = base_maker()
                    target = record
                    parts = field.split(".")
                    for part in parts[:-1]:
                        target = target[part]
                    target[parts[-1]] = value
                    with self.subTest(kind=base_name, field=field, value=repr(value)):
                        rows = collect.collect_records([record, COLLECT_SENTINEL])
                        self.assert_sentinel(rows)
        for target_name in ("call", "output"):
            for scope in ("top", "payload"):
                fields = TOP_FIELDS if scope == "top" else PAYLOAD_FIELDS
                for field in fields:
                    for value in MALFORMED:
                        call, output = response_base()
                        target = call if target_name == "call" else output
                        if scope == "payload":
                            target = target["payload"]
                        target[field] = value
                        with self.subTest(target=target_name, scope=scope,
                                          field=field, value=repr(value)):
                            rows = collect.collect_records(
                                [call, output, COLLECT_SENTINEL])
                            self.assert_sentinel(rows)

    def test_malformed_field_matrix_inner(self):
        fields = TOP_FIELDS + tuple("payload." + name for name in PAYLOAD_FIELDS) + tuple(
            "payload.item." + name for name in ITEM_FIELDS)
        for field in fields:
            for value in MALFORMED:
                record = inner_base()
                target = record
                parts = field.split(".")
                for part in parts[:-1]:
                    target = target[part]
                target[parts[-1]] = value
                with self.subTest(field=field, value=repr(value)):
                    rows = inner.project_records([record, INNER_SENTINEL])
                    self.assert_sentinel(rows)

    def test_combined_malformed_batch_keeps_later_valid_rows(self):
        records = []
        for field, value in (("type", []), ("type", {}), ("labels", {"type": []}),
                             ("labels", [{"type": {}}]), ("item.type", []),
                             ("item.result", {"content": [{"type": [], "text": "x"}]})):
            record = item_base()
            if field.startswith("item."):
                record["item"][field[5:]] = copy.deepcopy(value)
            else:
                record[field] = copy.deepcopy(value)
            records.append(record)
        self.assert_sentinel(collect.collect_text(text_of(records + [COLLECT_SENTINEL])))
        inner_records = []
        for field, value in (("type", []), ("payload.type", {}),
                             ("payload.item.type", []),
                             ("payload.item.result", {"content": [{"type": {}, "text": "x"}]})):
            record = inner_base()
            target = record
            parts = field.split(".")
            for part in parts[:-1]:
                target = target[part]
            target[parts[-1]] = copy.deepcopy(value)
            inner_records.append(record)
        self.assert_sentinel(inner.project_text(text_of(inner_records + [INNER_SENTINEL])))


if __name__ == "__main__":
    unittest.main()
