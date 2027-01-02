import hashlib
import json
import unittest

import collect
import command_match
import inner


HUGE = "9" * 5000
MALFORMED_SESSIONS = ([], {}, ["session"], {"id": "session"}, 7, True, 1.5)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def row(session, kind="missing-command", source="codex"):
    return {
        "session": digest(session), "kind": kind, "source": source,
        "critical": False, "regression": False,
    }


def command_item(item_id="cmd", exit_code=1, stdout="Unknown command: x", **extra):
    item = {
        "type": "CommandExecution", "id": item_id, "command": "echo hello",
        "status": "failed", "exit_code": exit_code, "stdout": stdout,
    }
    item.update(extra)
    return item


def mcp_item(item_id="mcp", status="failed", text="Unknown command: mcp"):
    return {
        "type": "McpToolCall", "id": item_id, "status": status,
        "result": {"content": [{"type": "text", "text": text}]},
    }


def collect_record(item, thread_id="s-good", **extra):
    record = {"type": "item.completed", "thread_id": thread_id, "item": item}
    record.update(extra)
    return record


def inner_record(item, thread_id="s-good", **extra):
    payload = {"type": "item_completed", "thread_id": thread_id, "item": item}
    payload.update(extra)
    return {"type": "event_msg", "payload": payload}


def session_meta(session):
    return {"type": "session_meta", "payload": {"id": session}}


def text_of(records):
    return "\n".join(map(json.dumps, records))


class MalformedScalars(unittest.TestCase):
    def test_oversized_exit_code_conversions_are_guarded(self):
        self.assertIsNone(collect._exit_code({"exit_code": HUGE}))
        self.assertIsNone(collect._exit_code({"exit_code": "-" + HUGE}))
        self.assertIsNone(collect._parse_exit_code_text("Exit code: " + HUGE))
        self.assertIsNone(collect._parse_exit_code_text("Process exited with code -" + HUGE))

        bad_command = collect_record(command_item("bad", HUGE), "s-bad")
        good_command = collect_record(command_item("good", 1), "s-later")
        self.assertEqual(collect.collect_text(text_of([bad_command, good_command])),
                         [row("s-later")])
        self.assertEqual(inner.project_text(text_of([
            inner_record(command_item("bad", HUGE), "s-bad"),
            inner_record(command_item("good", 1), "s-later"),
        ])), [row("s-later")])

        bad_mcp = collect_record({
            "type": "McpToolCall", "id": "mcp-big", "status": "failed",
            "result": {"content": [{"type": "text", "text": "Exit code: " + HUGE}]},
        }, "s-bad")
        self.assertEqual(collect.collect_text(text_of([bad_mcp, good_command])),
                         [row("s-later")])

        call = {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec_command", "call_id": "c1",
            "arguments": json.dumps({"cmd": "t-jira --compact"})}}
        bad_output = {"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "c1",
            "output": "Exit code: " + HUGE + "\nUnknown command: x"}}
        good_call = {**call, "payload": {**call["payload"], "call_id": "c2"}}
        good_output = {"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "c2",
            "output": "Exit code: 1\nUnknown command: x"}}
        records = [session_meta("s-pair"), call, bad_output, good_call, good_output]
        self.assertEqual(collect.collect_text(text_of(records)),
                         [row("s-pair", "jira-compact")])

    def test_malformed_json_numbers_preserve_later_valid_rows(self):
        collect_good = collect_record(command_item("good", 1), "s-good")
        inner_good = inner_record(command_item("good", 1), "s-good")
        for token in ("NaN", "Infinity", "-Infinity", "1e9999", "1e999999", "9" * 5000):
            bad_collect = (
                '{"type":"item.completed","thread_id":"s-bad","item":{'
                '"type":"CommandExecution","id":"bad","command":"echo hello",'
                '"exit_code":' + token + ',"stdout":"Unknown command: bad"}}')
            bad_inner = (
                '{"type":"event_msg","payload":{"type":"item_completed",'
                '"thread_id":"s-bad","item":{"type":"CommandExecution","id":"bad",'
                '"command":"echo hello","exit_code":' + token
                + ',"stdout":"Unknown command: bad"}}}')
            good_collect_text = json.dumps(collect_good)
            good_inner_text = json.dumps(inner_good)
            with self.subTest(token=token[:20], path="array"):
                self.assertEqual(collect.collect_text(
                    "[" + bad_collect + "," + good_collect_text + "]"), [row("s-good")])
                self.assertEqual(inner.project_text(
                    "[" + bad_inner + "," + good_inner_text + "]"), [row("s-good")])
            with self.subTest(token=token[:20], path="jsonl"):
                self.assertEqual(collect.collect_text(
                    bad_collect + "\n" + good_collect_text), [row("s-good")])
                self.assertEqual(inner.project_text(
                    bad_inner + "\n" + good_inner_text), [row("s-good")])

        parsed = command_match.json_loads("[1e9999, NaN, Infinity, " + HUGE + "]")
        self.assertTrue(all(value is command_match.MALFORMED_NUMBER for value in parsed))
        evidence_record = (
            '{"source":"review","session":"s-bad","type":"feedback",'
            '"message":"plain text","error":' + "9" * 5000 + '}')
        good_correction = {"source": "review", "session": "s-good",
                           "type": "correction", "message": "Unknown command: good"}
        self.assertEqual(collect.collect_text(
            "[" + evidence_record + "," + json.dumps(good_correction) + "]"),
            [row("s-good", source="review")])

    def test_collect_session_and_type_scalars_are_strict(self):
        good_item = command_item("good", 1)
        for value in MALFORMED_SESSIONS:
            with self.subTest(session=repr(value)):
                records = [
                    session_meta("s-context"),
                    collect_record(command_item("bad", 1), value),
                    collect_record(good_item, "s-later"),
                ]
                self.assertEqual(collect.collect_text(text_of(records)),
                                 [row("s-later")])
        for nested in ({"payload": {"thread_id": []}},
                       {"metadata": {"session_id": {}}},
                       {"meta": {"conversation_id": ["s"]}}):
            with self.subTest(nested=repr(nested)):
                bad = collect_record(command_item("bad", 1), "s-bad", **nested)
                bad.pop("thread_id")
                records = [session_meta("s-context"), bad,
                           collect_record(good_item, "s-later")]
                self.assertEqual(collect.collect_text(text_of(records)),
                                 [row("s-later")])

        for field, value in (("type", []), ("type", ["CommandExecution"]),
                             ("type", {}), ("type", None)):
            with self.subTest(item_type=repr(value)):
                bad = collect_record(command_item("bad", 1), "s-bad")
                bad["item"]["type"] = value
                self.assertEqual(collect.collect_text(text_of([
                    session_meta("s-context"), bad,
                    collect_record(good_item, "s-later")])), [row("s-later")])

        bad_top = collect_record(good_item, "s-bad")
        bad_top["type"] = ["item.completed"]
        self.assertEqual(collect.collect_text(text_of([
            session_meta("s-context"), bad_top,
            collect_record(good_item, "s-later")])), [row("s-later")])

        for value in MALFORMED_SESSIONS:
            with self.subTest(correction_session=repr(value)):
                bad = {"source": "review", "session": value, "type": "correction",
                       "message": "Unknown command: bad"}
                good = {"source": "review", "session": "s-later",
                        "type": "correction", "message": "Unknown command: good"}
                self.assertEqual(collect.collect_text(
                    text_of([session_meta("s-context"), bad, good]),
                    path_hint="events.json"), [row("s-later", source="review")])
        bad_id = {"source": "user", "id": [], "type": "user_correction",
                  "message": "Unknown command: bad"}
        self.assertEqual(collect.collect_text(text_of([
            session_meta("s-context"), bad_id,
            {"source": "user", "id": "s-later", "type": "user_correction",
             "message": "Unknown command: good"}]), path_hint="events.json"),
            [row("s-later", source="user")])

    def test_malformed_session_boundaries_clear_context_and_pending_calls(self):
        call = {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec_command", "call_id": "c1",
            "arguments": json.dumps({"cmd": "t-jira --compact"})}}
        output = {"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "c1",
            "output": "Process exited with code 2\nOutput:\nunknown --compact"}}
        malformed_boundaries = (
            {"type": "session_meta", "payload": {"id": []}},
            {"type": "session_meta", "payload": []},
            {"type": "thread.started", "thread_id": []},
            {"type": "thread.started", "thread_id": {}},
            {"type": "thread.started", "thread_id": 7},
        )
        for boundary in malformed_boundaries:
            with self.subTest(boundary=repr(boundary)):
                later_call = {**call, "session_id": "s-later",
                              "payload": {**call["payload"], "call_id": "c2"}}
                later_output = {**output, "session_id": "s-later",
                                "payload": {**output["payload"], "call_id": "c2"}}
                rows = collect.collect_text(text_of([
                    session_meta("s-old"), call, boundary,
                    output, later_call, later_output]))
                self.assertEqual(rows, [row("s-later", "jira-compact")])
                self.assertEqual(collect.collect_text(text_of([
                    session_meta("s-old"), call, boundary, output])), [])

    def test_inner_scalars_and_malformed_boundaries_are_strict(self):
        good_command = inner_record(command_item("good", 1), "s-later")
        for value in MALFORMED_SESSIONS:
            with self.subTest(thread_id=repr(value)):
                bad = inner_record(mcp_item("bad", "failed"), value)
                self.assertEqual(inner.project_text(text_of([
                    session_meta("s-context"), bad, good_command])),
                    [row("s-later")])
        for value in (["failed"], {"status": "failed"}, ["timed_out"], 1, True, 1.5):
            with self.subTest(status=repr(value)):
                bad = inner_record(mcp_item("bad", value), "s-bad")
                self.assertEqual(inner.project_text(text_of([
                    session_meta("s-context"), bad, good_command])),
                    [row("s-later")])
        for value in (["CommandExecution"], {"type": "CommandExecution"}, [], {}, None):
            with self.subTest(item_type=repr(value)):
                bad_item = command_item("bad", 1)
                bad_item["type"] = value
                bad = inner_record(bad_item, "s-bad")
                self.assertEqual(inner.project_text(text_of([
                    session_meta("s-context"), bad, good_command])),
                    [row("s-later")])
        bad_event = inner_record(command_item("bad", 1), "s-bad")
        bad_event["type"] = []
        self.assertEqual(inner.project_text(text_of([
            session_meta("s-context"), bad_event, good_command])),
            [row("s-later")])

        for boundary in ({"type": "session_meta", "payload": {"id": []}},
                         {"type": "session_meta", "payload": []},
                         {"type": "session_meta", "payload": {}}):
            with self.subTest(boundary=repr(boundary)):
                rows = inner.project_text(text_of([
                    session_meta("s-old"),
                    {"type": "event_msg", "payload": {
                        "type": "item_completed", "item": mcp_item("old", "failed")}},
                    boundary,
                    {"type": "event_msg", "payload": {
                        "type": "item_completed", "item": mcp_item("cleared", "failed")}},
                    inner_record(command_item("later", 1), "s-later"),
                ]))
                self.assertEqual(rows, [row("s-old"), row("s-later")])

    def test_valid_scalars_and_later_rows_still_work(self):
        self.assertEqual(command_match.normalize_item_type(["CommandExecution"]), "")
        self.assertEqual(command_match.normalize_label(["failed"]), "")
        self.assertEqual(collect._exit_code({"exit_code": "1"}), 1)
        self.assertEqual(collect._exit_code({"exit_code": -2}), -2)
        self.assertEqual(collect._parse_exit_code_text("Exit code: 2"), 2)

        collect_rows = collect.collect_text(text_of([
            session_meta("s-valid"),
            collect_record(command_item("bad", []), "s-bad"),
            collect_record(command_item("valid", "1", "Unknown command: valid"), "s-valid"),
            collect_record(command_item("later", 2, "unknown --compact",
                                        command="t-jira --compact"), "s-later"),
        ]))
        self.assertEqual(collect_rows, [
            row("s-valid"), row("s-later", "jira-compact")])
        inner_rows = inner.project_text(text_of([
            session_meta("s-valid"),
            inner_record(mcp_item("bad-status", ["failed"]), "s-bad"),
            inner_record(mcp_item("valid", "failed", "Unknown command: valid"), "s-valid"),
            inner_record(command_item("later", "2", "unknown --compact",
                                      command=["t-jira", "--compact"]), "s-later"),
        ]))
        self.assertEqual(inner_rows, [
            row("s-valid"), row("s-later", "jira-compact")])

    def test_inner_dedup_excludes_malformed_or_non_string_item_ids(self):
        huge_id = "9" * 66
        success_raw = (
            '{"type":"event_msg","payload":{"type":"item_completed",'
            '"thread_id":"s-ids","item":{"type":"CommandExecution",'
            '"id":' + huge_id + ',"command":"echo hello","exit_code":0,'
            '"stdout":"ok"}}}')
        literal_line = json.dumps(inner_record(
            command_item("malformed-json-number", 1), "s-ids"))
        self.assertEqual(inner.project_text(success_raw + "\n" + literal_line),
                         [row("s-ids")])

        for malformed_id, string_id in (([], "[]"), ({}, "{}"),
                                        (True, "True"), (False, "False")):
            with self.subTest(malformed_id=repr(malformed_id)):
                rows = inner.project_text(text_of([
                    inner_record(command_item(malformed_id, 0), "s-ids"),
                    inner_record(command_item(string_id, 1), "s-ids"),
                ]))
                self.assertEqual(rows, [row("s-ids")])
                rows = inner.project_text(text_of([
                    inner_record(command_item(malformed_id, 1), "s-ids"),
                    inner_record(command_item(string_id, 1), "s-ids"),
                ]))
                self.assertEqual(rows, [row("s-ids"), row("s-ids")])

        rows = inner.project_text(text_of([
            inner_record(command_item("dup-valid", 1), "s-ids"),
            inner_record(command_item("dup-valid", 1), "s-ids"),
            inner_record(command_item("clash-valid", 1), "s-ids"),
            inner_record(command_item("clash-valid", 2, "Unknown command: y"), "s-ids"),
        ]))
        self.assertEqual(rows, [row("s-ids")])

    def test_inner_dedup_conflicts_on_malformed_canonical_content(self):
        huge = "9" * 66
        prefix = (
            '{"type":"event_msg","payload":{"type":"item_completed",'
            '"thread_id":"s-ids","item":{"type":"CommandExecution",'
            '"id":"same","command":"echo hello","status":"failed","exit_code":1,'
            '"stdout":')
        malformed = prefix + huge + "}}}"
        literal_item = {
            "type": "CommandExecution", "id": "same", "command": "echo hello",
            "status": "failed", "exit_code": 1, "stdout": "malformed-json-number",
        }
        literal = json.dumps(inner_record(literal_item, "s-ids"))
        self.assertEqual(inner.project_text(malformed + "\n" + literal), [])
        self.assertEqual(inner.project_text(literal + "\n" + malformed), [])
        dup = json.dumps(inner_record(command_item("valid-dup", 1), "s-ids"))
        self.assertEqual(inner.project_text(dup + "\n" + dup), [row("s-ids")])

    def test_projector_bounds_and_thread_started_context_reset(self):
        huge_int = int("9" * 65)
        huge_record = inner_record(command_item("huge", huge_int), "s-ids")
        self.assertEqual(inner.project_records([huge_record]), [])
        self.assertEqual(inner.project_text(json.dumps(huge_record)), [])
        self.assertIsNone(collect._exit_code({"exit_code": huge_int}))
        valid = inner_record(command_item("ok", 1), "s-ids")
        self.assertEqual(inner.project_records([valid]), [row("s-ids")])
        self.assertEqual(inner.project_text(json.dumps(valid)), [row("s-ids")])
        self.assertEqual(collect._exit_code({"exit_code": 1}), 1)

        inner_records = [
            session_meta("s-old"),
            {"type": "event_msg", "payload": {
                "type": "item_completed", "item": mcp_item("old", "failed")}},
            {"type": "thread.started"},
            {"type": "event_msg", "payload": {
                "type": "item_completed", "item": mcp_item("stale", "failed")}},
            inner_record(command_item("later", 1), "s-later"),
        ]
        self.assertEqual(inner.project_text(text_of(inner_records)),
                         [row("s-old"), row("s-later")])
        collect_lines = [
            session_meta("s-old"), {"type": "thread.started"},
            {"type": "item.completed", "item": command_item("stale", 1)},
        ]
        self.assertEqual(collect.collect_text(text_of(collect_lines), path_hint="rollout.json"),
                         [row("rollout.json")])

    def test_inner_dedup_compares_effective_projection_both_orders(self):
        item = command_item("same", 1)
        base = inner_record(item, "s-env")
        variants = (
            inner_record(item, "s-env", critical=True),
            inner_record(item, "s-env", regression=True),
            inner_record(item, "s-env", failure_kind="lan-timeout"),
            {**base, "critical": True},
            {**base, "regression": True},
            {**base, "failure_kind": "generic"},
        )
        for other in variants:
            with self.subTest(other=other):
                self.assertEqual(inner.project_text(text_of([base, other])), [])
                self.assertEqual(inner.project_text(text_of([other, base])), [])
        self.assertEqual(inner.project_text(text_of([base, base])), [row("s-env")])
        critical = variants[0]
        self.assertEqual(inner.project_text(text_of([critical, critical])),
                         [{**row("s-env"), "critical": True}])
        kind = variants[2]
        self.assertEqual(inner.project_text(text_of([kind, kind])),
                         [{**row("s-env"), "kind": "lan-timeout"}])

    def test_exit_alias_parity_malformed_and_oversized_int(self):
        huge_int = 10 ** 64
        aliases = ("exit_code", "exitCode", "returncode", "return_code", "process_exit_code")
        base_item = command_item("alias", 1)
        base_item.pop("exit_code")
        for primary in aliases:
            for secondary in aliases:
                if secondary == primary:
                    continue
                for huge_key in (primary, secondary):
                    with self.subTest(primary=primary, secondary=secondary, huge=huge_key):
                        item = dict(base_item)
                        item[primary] = huge_int if huge_key == primary else 1
                        item[secondary] = huge_int if huge_key == secondary else 1
                        record = inner_record(item, "s-alias")
                        self.assertEqual(inner.project_records([record]), [row("s-alias")])
                        self.assertEqual(inner.project_text(text_of([record])), [row("s-alias")])
                        self.assertEqual(collect._exit_code(item), 1)
        all_huge = {**base_item, **{alias: huge_int for alias in aliases}, "process_exit_code": 1}
        all_huge_record = inner_record(all_huge, "s-alias")
        self.assertEqual(inner.project_records([all_huge_record]), [row("s-alias")])
        self.assertEqual(inner.project_text(text_of([all_huge_record])), [row("s-alias")])
        for alias in aliases:
            item = command_item("alias", 1)
            item.pop("exit_code")
            item[alias] = huge_int
            record = inner_record(item, "s-alias")
            self.assertEqual(inner.project_records([record]), [])
            self.assertEqual(inner.project_text(text_of([record])), [])
            self.assertIsNone(collect._exit_code(item))
        valid_item = {**command_item("alias", 1), "returncode": 1}
        valid = inner_record(valid_item, "s-alias")
        self.assertEqual(inner.project_records([valid]), [row("s-alias")])
        self.assertEqual(inner.project_text(text_of([valid])), [row("s-alias")])


if __name__ == "__main__":
    unittest.main()
