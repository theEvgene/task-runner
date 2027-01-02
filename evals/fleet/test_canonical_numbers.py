import hashlib
import json
import unittest

import collect
import command_match
import inner


def row(session="s-num", critical=False):
    return {
        "session": hashlib.sha256(session.encode("utf-8")).hexdigest(),
        "kind": "missing-command", "source": "codex",
        "critical": critical, "regression": False,
    }


def command_item(**extra):
    item = {
        "type": "CommandExecution", "id": "cmd", "command": "echo hello",
        "status": "failed", "exit_code": 1, "stdout": "Unknown command: x",
    }
    item.update(extra)
    return item


def event(item, **payload_extra):
    payload = {"type": "item_completed", "thread_id": "s-num", "item": item}
    payload.update(payload_extra)
    return {"type": "event_msg", "payload": payload}


class CanonicalNumbers(unittest.TestCase):
    def test_oversized_exit_code_duplicate_and_single_parity(self):
        huge = 10 ** 65
        record = event(command_item(id="dup", exit_code=huge, returncode=1))
        encoded = json.dumps(record)
        self.assertEqual(inner.project_records([record]), [row()])
        self.assertEqual(inner.project_text(encoded), [row()])
        self.assertEqual(inner.project_records([record, record]), [])
        self.assertEqual(inner.project_text(encoded + "\n" + encoded), [])
        self.assertEqual(inner.project_text("[" + encoded + "," + encoded + "]"), [])
        no_fallback = json.loads(encoded)
        no_fallback["payload"]["item"].pop("returncode")
        self.assertEqual(inner.project_records([no_fallback]), [])
        self.assertEqual(inner.project_text(json.dumps(no_fallback)), [])

    def test_recursive_normalization_preserves_bool_and_valid_numbers(self):
        boundary = 10 ** 64 - 1
        raw = {
            "big": 10 ** 65, "neg_big": -(10 ** 64), "max": boundary,
            "neg_max": -boundary, "nan": float("nan"), "inf": float("inf"),
            "ninf": float("-inf"), "ok_float": 1.5, "flag": True, "off": False,
            "nested": [10 ** 65, {"deep": (float("nan"), 7, False)}],
        }
        value = command_match.normalize_json_value(raw)
        for key in ("big", "neg_big", "nan", "inf", "ninf"):
            self.assertIs(value[key], command_match.MALFORMED_NUMBER)
        self.assertEqual(value["max"], boundary)
        self.assertEqual(value["neg_max"], -boundary)
        self.assertEqual(value["ok_float"], 1.5)
        self.assertIs(value["flag"], True)
        self.assertIs(value["off"], False)
        self.assertIs(value["nested"][0], command_match.MALFORMED_NUMBER)
        self.assertIs(value["nested"][1]["deep"][0], command_match.MALFORMED_NUMBER)
        self.assertEqual(value["nested"][1]["deep"][1], 7)
        self.assertIs(value["nested"][1]["deep"][2], False)
        self.assertEqual(raw["big"], 10 ** 65)
        self.assertIsNot(value["nested"], raw["nested"])

    def test_nested_and_id_numbers_match_text_reader(self):
        huge = 10 ** 65
        item = command_item(id=huge, metadata={"huge": huge, "flag": True, "n": 2})
        record = event(item)
        encoded = json.dumps(record)
        self.assertEqual(inner.project_records([record, record]), [row(), row()])
        self.assertEqual(inner.project_text(encoded + "\n" + encoded),
                         [row(), row()])

        item["id"] = "nested-id"
        encoded = json.dumps(record)
        self.assertEqual(inner.project_records([record]), [row()])
        self.assertEqual(inner.project_text(encoded), [row()])
        self.assertEqual(inner.project_records([record, record]), [])
        self.assertEqual(inner.project_text(encoded + "\n" + encoded), [])

        bad_float = event(command_item(
            id="bad-float", metadata={"nested": [float("inf"), {"x": float("nan")}]}))
        self.assertEqual(inner.project_records([bad_float]),
                         inner.project_text(json.dumps(bad_float)))
        self.assertEqual(inner.project_records([bad_float, bad_float]), [])
        self.assertEqual(inner.project_text(
            json.dumps(bad_float) + "\n" + json.dumps(bad_float)), [])

        valid = event(command_item(
            id="valid", metadata={"ok": True, "n": 2, "f": 1.5,
                                  "max": 10 ** 64 - 1}, critical=True))
        valid_text = json.dumps(valid)
        self.assertEqual(inner.project_records([valid, valid]),
                         [row(critical=True)])
        self.assertEqual(inner.project_text(valid_text + "\n" + valid_text),
                         [row(critical=True)])

        collect_record = {
            "type": "item.completed", "thread_id": "s-num",
            "item": command_item(id="c1", exit_code=huge, returncode=1)}
        self.assertEqual(collect.collect_records([collect_record]), [row()])
        self.assertEqual(collect.collect_text(json.dumps(collect_record)), [row()])
        bad_session = {
            "type": "item.completed", "thread_id": huge,
            "item": command_item(id="c2")}
        self.assertEqual(collect.collect_records([bad_session]), [])
        self.assertEqual(collect.collect_text(json.dumps(bad_session)), [])
        evidence = {
            "source": "review", "session": "s-num", "type": "feedback",
            "message": "boom", "payload": {"error": huge}}
        self.assertEqual(collect.collect_records([evidence]), [])
        self.assertEqual(collect.collect_text(json.dumps(evidence)), [])


if __name__ == "__main__":
    unittest.main()
