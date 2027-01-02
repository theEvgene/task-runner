import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import collect


def row(session, source="codex", kind="missing-command"):
    return {
        "session": hashlib.sha256(session.encode("utf-8")).hexdigest(),
        "kind": kind, "source": source, "critical": False, "regression": False,
    }


def codex_payload(session="sess-codex"):
    lines = [
        {"type": "session_meta", "payload": {"id": session}},
        {"type": "item.completed", "item": {
            "type": "CommandExecution", "id": "cmd", "command": "echo hello",
            "status": "failed", "exit_code": 1, "stdout": "Unknown command: x",
        }},
    ]
    return "\n".join(json.dumps(line) for line in lines)


HINTS = {
    "review.jsonl": "review",
    "t3.jsonl": "t3",
    "user.jsonl": "user",
    "journal.jsonl": "journal",
    "critic.jsonl": "review",
    "timeline.jsonl": "journal",
    "thread.jsonl": "t3",
    "human.jsonl": "user",
    "rollout.jsonl": "codex",
    "openai.jsonl": "codex",
}


class FilenameHint(unittest.TestCase):
    def test_codex_envelope_wins_over_filename_hints(self):
        text = codex_payload()
        expected = [row("sess-codex")]
        self.assertEqual(collect.collect_text(text, path_hint="stdin"), expected)
        with tempfile.TemporaryDirectory() as tmp:
            for name in HINTS:
                with self.subTest(hint=name):
                    path = Path(tmp) / name
                    path.write_text(text + "\n", encoding="utf-8")
                    self.assertEqual(collect.collect_file(path), expected)
                    self.assertEqual(
                        collect.collect_text(text, path_hint=name), expected)

    def test_ambiguous_correction_keeps_filename_fallback(self):
        text = json.dumps({
            "session": "sess-amb", "type": "correction",
            "message": "unexpected failure"})
        for name, source in HINTS.items():
            if source == "codex":
                continue
            with self.subTest(hint=name):
                self.assertEqual(
                    collect.collect_text(text, path_hint=name),
                    [row("sess-amb", source=source, kind="generic")])

    def test_ambiguous_tool_record_keeps_codex_filename_fallback(self):
        text = json.dumps({
            "session": "sess-tool", "type": "tool_call",
            "command": "python fail.py", "exit_code": 1, "output": "boom"})
        self.assertEqual(
            collect.collect_text(text, path_hint="review.jsonl"), [])
        self.assertEqual(
            collect.collect_text(text, path_hint="rollout.jsonl"),
            [row("sess-tool", kind="generic")])

    def test_explicit_source_beats_envelope_and_filename(self):
        text = json.dumps({
            "source": "review", "session": "sess-explicit",
            "type": "item.completed", "failure_kind": "missing-command",
            "message": "Unknown command: x",
            "item": {"type": "agent_message", "text": "x"},
        })
        for name in ("rollout.jsonl", "t3.jsonl"):
            with self.subTest(hint=name):
                self.assertEqual(
                    collect.collect_text(text, path_hint=name),
                    [row("sess-explicit", source="review")])


if __name__ == "__main__":
    unittest.main()
