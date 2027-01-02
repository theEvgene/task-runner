import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import collect


RAW = "RAW-PRIVATE-MARKER-9384"


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Collect(unittest.TestCase):
    def codex_lines(self):
        return [
            {"type": "thread.started", "thread_id": "session-" + RAW},
            {"type": "item.started", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "status": "in_progress"}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": "t-jira read-fields --issue X --compact",
                "aggregated_output": "error: unknown option --compact " + RAW,
                "exit_code": 2, "status": "completed"}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": "t-lan status --wait 5",
                "aggregated_output": "operation timed out after 5s " + RAW,
                "exit_code": 1, "status": "failed"}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": "t-lan diag",
                "aggregated_output": "Unknown command: diag " + RAW,
                "exit_code": 2}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": "python failing.py",
                "aggregated_output": "boom " + RAW,
                "exit_code": 1}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": "python docs.py",
                "aggregated_output": "Unknown command: example in docs " + RAW,
                "exit_code": 0}},
            {"type": "item.completed", "item": {
                "type": "agent_message", "text": "Unknown command: not a tool " + RAW}},
        ]

    def test_codex_jsonl_classifies_tool_failures_and_hashes_session(self):
        text = "\n".join(
            [json.dumps(line) for line in self.codex_lines()] + ["{broken " + RAW]
        )
        rows = collect.collect_text(text, path_hint="rollout.jsonl")
        self.assertEqual(
            [row["kind"] for row in rows],
            ["jira-compact", "lan-timeout", "missing-command", "generic"],
        )
        self.assertTrue(all(row["source"] == "codex" for row in rows))
        self.assertTrue(all(row["session"] == digest("session-" + RAW) for row in rows))
        self.assertEqual([row["critical"] for row in rows], [True, True, True, False])
        self.assertEqual([row["regression"] for row in rows], [False] * 4)
        serialized = json.dumps(rows)
        self.assertNotIn(RAW, serialized)
        self.assertNotIn("session-" + RAW, serialized)
        for row in rows:
            self.assertEqual(tuple(row), collect.FIELDS)
            self.assertIs(type(row["critical"]), bool)
            self.assertIs(type(row["regression"]), bool)

    def test_sanitized_correction_sources_and_flags(self):
        events = [
            {"source": "t3", "session": "s-t3", "type": "correction",
             "text": "Jira invented --compact " + RAW},
            {"schema": "operation-timings-event/1", "source": "journal",
             "session": "s-journal", "outcome": "timeout",
             "action_type": "t-lan run " + RAW},
            {"role": "reviewer", "thread_id": "s-review",
             "comment": "Unknown command: diag " + RAW},
            {"source": "user", "id": "s-user",
             "message": "generic wrong behavior " + RAW},
            {"source": "review", "session": "s-flags",
             "text": "Jira --compact " + RAW, "critical": "false",
             "regression": 0},
        ]
        rows = collect.collect_text(json.dumps(events), path_hint="events.json")
        self.assertEqual([row["source"] for row in rows],
                         ["t3", "journal", "review", "user", "review"])
        self.assertEqual([row["kind"] for row in rows],
                         ["jira-compact", "lan-timeout", "missing-command",
                          "generic", "jira-compact"])
        self.assertEqual(
            [row["session"] for row in rows],
            [digest(value) for value in (
                "s-t3", "s-journal", "s-review", "s-user", "s-flags")],
        )
        self.assertEqual([row["critical"] for row in rows],
                         [True, True, True, False, False])
        self.assertEqual([row["regression"] for row in rows],
                         [True, True, True, True, False])
        self.assertEqual([tuple(row) for row in rows], [collect.FIELDS] * 5)
        self.assertNotIn(RAW, json.dumps(rows))

    def test_unknown_input_labels_are_not_echoed(self):
        record = {
            "source": "private-" + RAW, "type": "correction",
            "thread_id": "private-session-" + RAW,
            "text": "Unknown command: private " + RAW,
            "extra": "must-not-leak " + RAW,
        }
        rows = collect.collect_text("\n".join([json.dumps(record), "[]", "42"]))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn(row["source"], collect.SOURCES)
        self.assertIn(row["kind"], collect.KINDS)
        self.assertEqual(tuple(row), collect.FIELDS)
        self.assertNotIn(RAW, json.dumps(row))

    def test_codex_error_event_and_success_controls(self):
        lines = [
            {"type": "thread.started", "thread_id": "err-session"},
            {"type": "error", "message": "Unknown command: missing " + RAW},
            {"type": "turn.completed", "usage": {}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "true",
                "aggregated_output": "timed out? no", "exit_code": 0,
                "status": "completed"}},
        ]
        rows = collect.collect_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [{
            "session": digest("err-session"),
            "kind": "missing-command",
            "source": "codex",
            "critical": True,
            "regression": False,
        }])

    def test_cli_multiple_files_emits_only_json_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "one.jsonl"
            second = Path(tmp) / "two.json"
            first.write_text(
                json.dumps({"type": "thread.started", "thread_id": "cli-" + RAW}) + "\n"
                + json.dumps({"type": "item.completed", "item": {
                    "type": "command_execution", "command": "t-jira --compact " + RAW,
                    "exit_code": 2}}) + "\n",
                encoding="utf-8")
            second.write_text(json.dumps([
                {"source": "user", "session": "u-" + RAW,
                 "message": "Unknown command: nope " + RAW}
            ]), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(Path(collect.__file__)), str(first), str(second)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = json.loads(proc.stdout)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {
            "session": digest("cli-" + RAW),
            "kind": "jira-compact",
            "source": "codex",
            "critical": True,
            "regression": False,
        })
        self.assertEqual(rows[1], {
            "session": digest("u-" + RAW),
            "kind": "missing-command",
            "source": "user",
            "critical": True,
            "regression": True,
        })
        self.assertNotIn(RAW, proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_cli_missing_file_is_an_error_without_raw_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / ("missing-" + RAW + ".jsonl")
            proc = subprocess.run(
                [sys.executable, str(Path(collect.__file__)), str(missing)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn(RAW, proc.stderr)


if __name__ == "__main__":
    unittest.main()
