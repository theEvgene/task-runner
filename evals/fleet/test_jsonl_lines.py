import hashlib
import json
import unittest

import collect
import inner


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def expected(session):
    return {
        "session": digest(session), "kind": "missing-command", "source": "codex",
        "critical": False, "regression": False,
    }


def metadata(session):
    return {"type": "session_meta", "payload": {"id": session}}


def failure_item():
    return {
        "type": "CommandExecution", "id": "cmd", "command": "echo hello",
        "status": "failed", "exit_code": 1, "stdout": "Unknown command: x",
    }


class JsonlLines(unittest.TestCase):
    def test_literal_unicode_separators_and_line_endings(self):
        for suffix in ("\u2028", "\u2029", "\u0085", "\n", "\r\n"):
            session_b = "sess-b" + suffix + "-tail"
            for newline in ("\n", "\r\n"):
                with self.subTest(suffix=repr(suffix), newline=repr(newline)):
                    collect_lines = [
                        metadata("sess-a"), metadata(session_b),
                        {"type": "item.completed", "item": failure_item()}]
                    collect_text = newline.join(
                        json.dumps(line, ensure_ascii=False) for line in collect_lines)
                    self.assertEqual(collect.collect_text(collect_text),
                                     [expected(session_b)])
                    self.assertEqual(collect.collect_records(collect_lines),
                                     [expected(session_b)])

                    inner_lines = [
                        metadata("sess-a"), metadata(session_b),
                        {"type": "event_msg", "payload": {
                            "type": "item_completed", "item": failure_item()}}]
                    inner_text = newline.join(
                        json.dumps(line, ensure_ascii=False) for line in inner_lines)
                    self.assertEqual(inner.project_text(inner_text),
                                     [expected(session_b)])
                    self.assertEqual(inner.project_records(inner_lines),
                                     [expected(session_b)])


if __name__ == "__main__":
    unittest.main()
