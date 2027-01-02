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


def response_call(call_id, arguments):
    return {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec_command",
        "call_id": call_id, "arguments": json.dumps({"cmd": arguments})}}


def response_output(call_id, output):
    return {"type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": output}}


def collect_lines(lines):
    return collect.collect_text("\n".join(map(json.dumps, lines)))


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
        self.assertEqual([row["critical"] for row in rows], [False] * 4)
        self.assertEqual([row["regression"] for row in rows], [False] * 4)
        serialized = json.dumps(rows)
        self.assertNotIn(RAW, serialized)
        self.assertNotIn("session-" + RAW, serialized)
        for row in rows:
            self.assertEqual(tuple(row), collect.FIELDS)
            self.assertIs(type(row["critical"]), bool)
            self.assertIs(type(row["regression"]), bool)

    def test_response_item_pairing_fixture_contract(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "fixture"}},
            response_call("c", "t-jira read-fields --compact"),
            response_output("c", "Process exited with code 2\nOutput:\nunknown flag --compact"),
            {"source": "review", "session": "fixture", "type": "correction",
             "failure_kind": "jira-compact", "message": "t-jira unsupported --compact"},
        ]
        expected = [
            {"session": digest("fixture"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("fixture"), "kind": "jira-compact", "source": "review",
             "critical": False, "regression": False},
        ]
        text = "\n".join(map(json.dumps, lines))
        self.assertEqual(collect.collect_text(text), expected)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout.jsonl"
            path.write_text(text + "\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(Path(collect.__file__)), str(path)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), expected)

    def test_response_item_exit_evidence_formats_and_controls(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "fmt"}},
            response_call("zero-process", "t-jira --compact"),
            response_output("zero-process",
                            "Process exited with code 0\nOutput:\nunknown --compact " + RAW),
            response_call("zero-exit", "t-lan run"),
            response_output("zero-exit", "Exit code: 0\nOutput:\ntimed out " + RAW),
            response_call("zero-return", "t-lan run"),
            response_output("zero-return", "returned exit code 0\nOutput:\nUnknown command: x"),
            response_call("timeout", "t-lan run"),
            response_output("timeout", "Process exited with code 2\nOutput:\ntimed out " + RAW),
            response_call("generic", "python script.py"),
            response_output("generic", "Exit code: 1\nOutput:\nexploded " + RAW),
            response_call("missing", "t-lan missing"),
            response_output("missing",
                            "Command exited with status 127\nOutput:\nUnknown command: missing"),
            response_call("unknown", "t-jira --compact"),
            response_output("unknown",
                            "unknown exit state; --compact timed out " + RAW),
            response_call("unpaired", "t-jira --compact"),
            response_output("not-this-call", "Process exited with code 3\nOutput:\n--compact"),
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": "Unknown command: metadata mention --compact " + RAW}},
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows],
                         ["lan-timeout", "generic", "missing-command"])
        self.assertTrue(all(row["source"] == "codex" for row in rows))
        self.assertTrue(all(row["session"] == digest("fmt") for row in rows))
        self.assertTrue(all(not row["critical"] and not row["regression"] for row in rows))
        self.assertNotIn(RAW, json.dumps(rows))

    def test_response_item_pairs_are_scoped_by_session_meta_id(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("shared", "t-jira --compact"),
            {"type": "session_meta", "payload": {"id": "session-b"}},
            response_output("shared", "Process exited with code 2\nOutput:\nunknown --compact"),
            response_call("second", "t-lan run"),
            response_output("second", "Exit code: 1\nOutput:\ntimed out"),
        ]
        rows = collect_lines(lines)
        self.assertEqual(rows, [{
            "session": digest("session-b"),
            "kind": "lan-timeout",
            "source": "codex",
            "critical": False,
            "regression": False,
        }])

    def test_response_item_explicit_session_overrides_context_without_cross_pairing(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("one", "t-jira --compact"),
            {**response_output("one", "Process exited with code 2\nOutput:\nunknown --compact"),
             "session_id": "session-b"},
            {**response_output("one", "Process exited with code 2\nOutput:\nunknown --compact"),
             "session_id": "session-a"},
        ]
        self.assertEqual(collect_lines(lines), [
            {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False}])

    def test_response_item_payload_session_and_conflicting_explicit_ids(self):
        payload_call = response_call("two", "t-lan run")
        payload_call["payload"]["session_id"] = "session-b"
        conflict = response_output("three", "Exit code: 2\nOutput:\nunknown --compact")
        conflict["session_id"] = "session-a"
        conflict["payload"]["session_id"] = "session-b"
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            payload_call,
            {**response_output("two", "Exit code: 1\nOutput:\ntimed out"),
             "session_id": "session-b"},
            response_call("three", "t-jira --compact"),
            conflict,
            {**response_output("three", "Exit code: 2\nOutput:\nunknown --compact"),
             "session_id": "session-a"},
        ]
        self.assertEqual(collect_lines(lines), [
            {"session": digest("session-b"), "kind": "lan-timeout", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False}])

    def test_response_item_same_session_success_emits_nothing(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            {**response_call("ok", "t-jira --compact"), "session_id": "session-b"},
            {**response_output("ok", "Process exited with code 0\nOutput:\n--compact"),
             "session_id": "session-b"},
            response_call("plain-ok", "t-jira --compact"),
            response_output("plain-ok", "Exit code: 0\nOutput:\nunknown --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_response_item_duplicate_outputs_are_ambiguous_in_either_order(self):
        for outputs in (
            ["Process exited with code 2\nOutput:\nunknown --compact",
             "Process exited with code 0\nOutput:\nunknown --compact"],
            ["Process exited with code 0\nOutput:\nunknown --compact",
             "Process exited with code 2\nOutput:\nunknown --compact"],
        ):
            lines = [
                {"type": "session_meta", "payload": {"id": "fixture"}},
                response_call("c", "t-jira read-fields --compact"),
                *[response_output("c", output) for output in outputs],
            ]
            self.assertEqual(collect_lines(lines), [])

    def test_response_item_duplicate_calls_are_ambiguous_regardless_of_order(self):
        for calls in (
            [response_call("c", "t-jira --compact")] * 2,
            [response_call("c", "t-jira --compact"), response_call("c", "t-lan run")],
        ):
            lines = [
                {"type": "session_meta", "payload": {"id": "fixture"}},
                *calls,
                response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
            ]
            self.assertEqual(collect_lines(lines), [])
        lines = [
            {"type": "session_meta", "payload": {"id": "fixture"}},
            response_call("c", "t-jira --compact"),
            response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
            response_call("c", "t-jira --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_response_item_unique_calls_survive_ambiguity(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "fixture"}},
            response_call("clean", "t-jira --compact"),
            response_output("clean", "Process exited with code 2\nOutput:\nunknown --compact"),
            response_call("dup", "t-lan run"),
            response_output("dup", "Exit code: 1\nOutput:\ntimed out"),
            response_output("dup", "Exit code: 0\nOutput:\ntimed out"),
            response_call("success", "t-jira --compact"),
            response_output("success", "Exit code: 0\nOutput:\n--compact"),
        ]
        self.assertEqual(collect_lines(lines), [
            {"session": digest("fixture"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False}])

    def test_response_item_nested_metadata_and_meta_sessions_override_context(self):
        variants = (
            lambda out: {**out, "metadata": {"session_id": "session-b"}},
            lambda out: {**out, "meta": {"session_id": "session-b"}},
            lambda out: {"type": "response_item", "payload": {
                **out["payload"], "metadata": {"session_id": "session-b"}}},
            lambda out: {"type": "response_item", "payload": {
                **out["payload"], "meta": {"session_id": "session-b"}}},
        )
        for index, wrap in enumerate(variants):
            call_id = f"nested-{index}"
            lines = [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                response_call(call_id, "t-jira --compact"),
                wrap(response_output(call_id, "Process exited with code 2\nOutput:\nunknown --compact")),
                {**response_output(call_id, "Process exited with code 2\nOutput:\nunknown --compact"),
                 "session_id": "session-a"},
            ]
            self.assertEqual(collect_lines(lines), [
                {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
                 "critical": False, "regression": False}])
        conflict = response_output("conflict", "Process exited with code 2\nOutput:\nunknown --compact")
        conflict["session_id"] = "session-a"
        conflict["payload"]["meta"] = {"session_id": "session-b"}
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("conflict", "t-jira --compact"),
            conflict,
            {**response_output("conflict", "Process exited with code 2\nOutput:\nunknown --compact"),
             "session_id": "session-a"},
        ]
        self.assertEqual(len(collect_lines(lines)), 1)

    def test_codex_metadata_success_unknown_and_argument_mentions_emit_nothing(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "none-" + RAW}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": "Jira --compact timed out Unknown command: x " + RAW}},
            response_call("only-call", "t-jira --compact timed out"),
            response_call("good", "t-jira --compact"),
            response_output("good", "Process exited with code 0\nOutput:\n--compact " + RAW),
            response_call("no-exit", "t-jira --compact"),
            response_output("no-exit", "failed? unknown state --compact " + RAW),
            {"type": "error", "message": "Unknown command: only mention " + RAW},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "aggregated_output": "Unknown command: mention " + RAW}},
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_sanitized_correction_requires_positive_evidence_and_defaults_false(self):
        events = [
            {"source": "t3", "session": "s-t3", "type": "correction",
             "text": "Jira invented --compact " + RAW},
            {"schema": "operation-timings-event/1", "source": "journal",
             "session": "s-journal", "outcome": "timeout",
             "action_type": "t-lan run " + RAW},
            {"role": "reviewer", "thread_id": "s-review", "type": "review_finding",
             "comment": "Unknown command: diag " + RAW},
            {"source": "user", "id": "s-user", "type": "user_correction",
             "message": "generic wrong behavior " + RAW},
            {"source": "review", "session": "s-flags", "type": "correction",
             "text": "Jira --compact " + RAW, "critical": "false",
             "regression": 0},
            {"source": "review", "session": "s-urgent", "type": "correction",
             "text": "Jira --compact " + RAW, "critical": True,
             "regression": "yes"},
            {"source": "review", "session": "s-high", "type": "correction",
             "text": "Jira --compact " + RAW, "severity": "high"},
        ]
        rows = collect.collect_text(json.dumps(events), path_hint="events.json")
        self.assertEqual([row["source"] for row in rows],
                         ["t3", "journal", "review", "user", "review", "review", "review"])
        self.assertEqual([row["kind"] for row in rows],
                         ["jira-compact", "lan-timeout", "missing-command",
                          "generic", "jira-compact", "jira-compact", "jira-compact"])
        self.assertEqual(
            [row["session"] for row in rows],
            [digest(value) for value in (
                "s-t3", "s-journal", "s-review", "s-user",
                "s-flags", "s-urgent", "s-high")],
        )
        self.assertEqual([row["critical"] for row in rows],
                         [False, False, False, False, False, True, False])
        self.assertEqual([row["regression"] for row in rows],
                         [False, False, False, False, False, True, False])
        self.assertEqual([tuple(row) for row in rows], [collect.FIELDS] * 7)
        self.assertNotIn(RAW, json.dumps(rows))

    def test_sanitized_negative_controls_emit_nothing(self):
        events = [
            {"source": "t3", "session": "no-1", "type": "metadata",
             "text": "Jira --compact timed out Unknown command: x " + RAW},
            {"source": "user", "session": "no-2", "type": "message",
             "message": "Does not support --compact; maybe timeout " + RAW},
            {"source": "review", "session": "no-3", "type": "review",
             "verdict": "approved", "comment": "LGTM " + RAW},
            {"source": "t3", "session": "no-4", "type": "correction",
             "status": "success", "text": "--compact " + RAW},
            {"schema": "operation-timings-event/1", "source": "journal",
             "session": "no-5", "outcome": "unknown",
             "action_type": "t-lan timeout " + RAW},
            {"source": "t3", "session": "no-6", "type": "correction",
             "success": True, "error": "--compact " + RAW},
            {"source": "t3", "session": "no-7", "type": "message",
             "text": "plain discussion of Unknown command and --compact " + RAW},
        ]
        self.assertEqual(collect.collect_text(json.dumps(events)), [])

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
                 "type": "user_correction", "message": "Unknown command: nope " + RAW}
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
            "critical": False,
            "regression": False,
        })
        self.assertEqual(rows[1], {
            "session": digest("u-" + RAW),
            "kind": "missing-command",
            "source": "user",
            "critical": False,
            "regression": False,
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
