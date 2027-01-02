import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import collect
import inner


RAW = "RAW-PRIVATE-MARKER-9384"


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def row(session, kind, critical=False, regression=False):
    return {
        "session": digest(session),
        "kind": kind,
        "source": "codex",
        "critical": critical,
        "regression": regression,
    }


def session_meta(session_id):
    return {
        "timestamp": "2026-12-27T10:00:00.000Z",
        "type": "session_meta",
        "payload": {
            "id": session_id,
            "timestamp": "2026-12-27T10:00:00.000Z",
            "cwd": "C:\\work",
            "originator": "codex_cli_rs",
            "cli_version": "0.179.0",
            "source": "cli",
            "model_provider": "openai",
        },
    }


def item_completed(item, thread_id=None, payload_extra=None):
    payload = {
        "type": "item_completed",
        "turn_id": "turn-1",
        "item": item,
        "started_at_ms": 1730000000000,
        "completed_at_ms": 1730000001000,
    }
    if thread_id is not None:
        payload["thread_id"] = thread_id
    if payload_extra:
        payload.update(payload_extra)
    return {"timestamp": "2026-12-27T10:00:01.000Z", "type": "event_msg",
            "payload": payload}


def command_item(item_id, command, output, exit_code, status=None, **extra):
    item = {
        "type": "CommandExecution",
        "id": item_id,
        "process_id": "proc-" + item_id,
        "command": command,
        "cwd": "C:\\work",
        "parsed_cmd": [],
        "source": "unified_exec",
        "status": status or ("failed" if exit_code else "completed"),
        "stdout": output,
        "stderr": "",
        "aggregated_output": output,
        "exit_code": exit_code,
        "duration": {"secs": 0, "nanos": 1000000},
        "formatted_output": output,
    }
    item.update(extra)
    return item


def mcp_item(item_id, status="failed", result_text="", **extra):
    item = {
        "type": "McpToolCall",
        "id": item_id,
        "server": "t-lan",
        "tool": "run",
        "arguments": {"path": "C:\\missing"},
        "readOnlyHint": True,
        "status": status,
        "result": {
            "content": [{"type": "text", "text": result_text}],
            "isError": status != "completed",
            "_meta": {},
        },
        "duration": {"secs": 0, "nanos": 5000000},
    }
    item.update(extra)
    return item


class Inner(unittest.TestCase):
    def test_projects_real_item_completed_command_and_mcp_failures(self):
        session = "thread-" + RAW
        meta = "meta-" + RAW
        override = "override-" + RAW
        lines = [
            session_meta(meta),
            item_completed(command_item(
                "cmd-jira", ["t-jira", "read-fields", "--issue", "X", "--compact"],
                "error: unknown option --compact " + RAW, 2), session),
            item_completed(command_item(
                "cmd-timeout", ["t-lan", "status", "--wait", "5"],
                "operation timed out after 5s " + RAW, 1), session),
            item_completed(command_item(
                "cmd-lan-flag", ["t-lan", "run", "--timeout-seconds", "5"],
                "operation timed out after 5s " + RAW, 1), session),
            item_completed(command_item(
                "cmd-generic", ["python", "failing.py"], "boom " + RAW, 7), session),
            item_completed(command_item(
                "cmd-json", ["python", "json_tool.py", "--compact"],
                "unknown flag --compact " + RAW, 2), session),
            item_completed(command_item(
                "cmd-zero", ["t-jira", "--compact"],
                "Unknown command: timed out " + RAW, 0), session),
            item_completed(mcp_item(
                "mcp-generic", result_text="connection refused " + RAW), session),
            item_completed(mcp_item(
                "mcp-missing", result_text="unknown command: diag " + RAW), session),
            item_completed(mcp_item(
                "mcp-ok", status="completed",
                result_text="timed out --compact unknown command " + RAW), session),
            item_completed({
                "type": "AgentMessage", "id": "agent-1",
                "content": [{"type": "text", "text": "Unknown command " + RAW}],
                "phase": "final_answer", "delivery": "final",
            }, session),
            {
                "timestamp": "2026-12-27T10:00:02.000Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call", "name": "exec_command",
                    "call_id": "c1",
                    "arguments": json.dumps({"cmd": "t-jira --compact"}),
                },
            },
            {
                "timestamp": "2026-12-27T10:00:03.000Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output", "call_id": "c1",
                    "output": "Process exited with code 2\nOutput:\n--compact " + RAW,
                },
            },
            {
                "timestamp": "2026-12-27T10:00:04.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "exec_command_end",
                    "call_id": "c2", "command": ["t-lan", "status"],
                    "aggregated_output": "timed out " + RAW, "exit_code": 1,
                },
            },
            item_completed(command_item(
                "cmd-fallback", ["t-lan", "status"],
                "operation timed out " + RAW, 1)),
            item_completed(command_item(
                "cmd-override", ["python", "script.py"], "boom " + RAW, 1),
                override),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)),
                                  path_hint="rollout.jsonl")
        self.assertEqual(rows, [
            row(session, "jira-compact"),
            row(session, "generic"),
            row(session, "lan-timeout"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "missing-command"),
            row(meta, "generic"),
            row(override, "generic"),
        ])
        serialized = json.dumps(rows)
        self.assertNotIn(RAW, serialized)
        self.assertNotIn(session, serialized)
        for record in rows:
            self.assertEqual(tuple(record), collect.FIELDS)
            self.assertIs(type(record["critical"]), bool)
            self.assertIs(type(record["regression"]), bool)

    def test_comments_and_end_of_options_stay_generic_in_inner(self):
        session = "s-shell-" + RAW
        lines = [
            session_meta(session),
            item_completed(command_item(
                "comment-jira", "t-jira read X # --compact",
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "comment-lan", "t-lan status # --timeout-seconds 5",
                "timed out " + RAW, 1), session),
            item_completed(command_item(
                "endopts-jira", ["t-jira", "read", "--", "--compact"],
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "endopts-lan", ["t-lan", "run", "--", "--timeout-seconds", "5"],
                "timed out " + RAW, 1), session),
            item_completed(command_item(
                "comment-argv", ["t-jira", "read", "X", "#", "--compact"],
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "active-jira", ["t-jira", "--compact", "--", "ignored"],
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "active-lan", "t-lan --timeout-seconds 5 # note",
                "timed out " + RAW, 1), session),
            item_completed(command_item(
                "comment-newline", "t-jira --compact # comment\nother-tool",
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "comment-crlf", "t-lan run --timeout-seconds 5\r\nother-tool",
                "timed out " + RAW, 1), session),
            item_completed(command_item(
                "comment-semi", "t-jira --compact # ; ignored",
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "comment-quote", "t-jira --compact # 'unclosed",
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "compound-op", "t-jira --compact && t-lan --timeout-seconds 5",
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "quoted-op", 't-jira read "X;Y" --compact',
                "unknown --compact " + RAW, 2), session),
            item_completed(command_item(
                "comment-endopts", "t-lan --timeout-seconds 5 -- # note",
                "timed out " + RAW, 1), session),
            item_completed(command_item(
                "argv-comment-pos", ["t-jira", "--compact", "#", "ignored"],
                "unknown --compact " + RAW, 2), session),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "jira-compact"),
            row(session, "lan-timeout"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "jira-compact"),
            row(session, "jira-compact"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "lan-timeout"),
            row(session, "jira-compact"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_nested_and_conflicting_command_candidates_in_inner(self):
        session = "s-origin-" + RAW
        lines = [
            session_meta(session),
            item_completed(command_item(
                "nested-result", "echo hello", "boom " + RAW, 1,
                result={"command": "t-jira --compact"}), session),
            item_completed(command_item(
                "conflict-kinds", "t-jira --compact", "boom " + RAW, 1,
                cmd="t-lan run --timeout-seconds 5"), session),
            item_completed(command_item(
                "conflict-args", "t-jira --compact", "boom " + RAW, 1,
                arguments=json.dumps({"cmd": "echo hello"})), session),
            item_completed(command_item(
                "positive-result", "t-jira --compact", "unknown --compact " + RAW, 2,
                result={"command": "t-lan run --timeout-seconds 5"}), session),
            item_completed(command_item(
                "positive-meta", "t-lan run --timeout-seconds 5",
                "timed out " + RAW, 1,
                metadata={"command": "t-jira --compact"}), session),
            item_completed(command_item(
                "positive-same-kind", "t-jira --compact",
                "unknown --compact " + RAW, 2,
                arguments=json.dumps({"cmd": "t-jira read --compact"})), session),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "jira-compact"),
            row(session, "lan-timeout"),
            row(session, "jira-compact"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_output_fields_never_attribute_inner(self):
        session = "s-out-" + RAW
        false_positive = {
            "command": "t-jira --compact",
            "cmd": ["t-lan", "run", "--timeout-seconds", "5"],
            "failure_kind": "jira-compact",
            "arguments": json.dumps({"cmd": "t-jira --compact"}),
        }
        lines = [
            session_meta(session),
            item_completed(command_item(
                "generic-output-fields", "echo hello", "t-jira --compact " + RAW, 1,
                result=false_positive, metadata=false_positive), session),
            item_completed({
                **command_item("generic-output", "echo hello", "boom " + RAW, 1),
                "output": false_positive}, session),
            item_completed(command_item(
                "generic-arguments", "echo hello", "boom " + RAW, 1,
                arguments=json.dumps({"cmd": "t-lan --timeout-seconds 5"})), session),
            item_completed(command_item(
                "positive-jira", "t-jira --compact", "unknown --compact " + RAW, 2,
                result=false_positive, metadata=false_positive), session),
            item_completed(command_item(
                "positive-lan", ["t-lan", "run", "--timeout-seconds", "5"],
                "timed out " + RAW, 1, result=false_positive), session),
            item_completed(command_item(
                "diagnostic", "echo hello", "Unknown command: nope " + RAW, 2),
                session),
            item_completed(command_item(
                "explicit-label", "echo hello", "boom " + RAW, 1,
                failure_kind="lan-timeout", result=false_positive), session),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "jira-compact"),
            row(session, "lan-timeout"),
            row(session, "missing-command"),
            row(session, "lan-timeout"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_flags_and_explicit_kind_use_collect_helpers(self):
        session = "s-flags-" + RAW
        lines = [
            session_meta(session),
            item_completed(command_item(
                "flagged", ["python", "script.py"], "boom " + RAW, 1,
                failure_kind="lan-timeout", critical=True, regression="yes"),
                session),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [row(session, "lan-timeout", True, True)])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_mcp_status_normalizes_both_sides_and_includes_timed_out(self):
        session = "s-mcp-status-" + RAW
        lines = [
            session_meta(session),
            item_completed(mcp_item(
                "mcp-timed-out", status="timed_out",
                result_text="boom " + RAW), session),
            item_completed(mcp_item(
                "mcp-timed-out-hyphen", status="timed-out",
                result_text="boom " + RAW), session),
            item_completed(mcp_item(
                "mcp-timed-out-case", status="Timed_Out",
                result_text="boom " + RAW), session),
            item_completed(mcp_item(
                "mcp-error", status="error",
                result_text="Unknown command: diag " + RAW), session),
            item_completed(mcp_item(
                "mcp-ok", status="completed",
                result_text="timed_out timeout failed " + RAW), session),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row(session, "generic"),
            row(session, "generic"),
            row(session, "generic"),
            row(session, "missing-command"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_empty_session_meta_clears_context(self):
        before = "before-" + RAW
        after = "after-" + RAW
        lines = [
            session_meta(before),
            item_completed(command_item(
                "first", ["python", "a.py"], "boom " + RAW, 1)),
            {"timestamp": "2026-12-27T10:00:02.000Z", "type": "session_meta",
             "payload": {}},
            item_completed(command_item(
                "cleared", ["python", "b.py"], "boom " + RAW, 1)),
            item_completed(command_item(
                "explicit", ["python", "c.py"], "boom " + RAW, 1), after),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row(before, "generic"),
            row(after, "generic"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_dedup_identical_ids_per_session_and_skip_conflicts(self):
        lines = [
            session_meta("meta-dedup-" + RAW),
            item_completed(command_item(
                "dup", ["t-jira", "--compact"], "unknown option --compact " + RAW, 2),
                "sess-a"),
            item_completed(command_item(
                "dup", ["t-jira", "--compact"], "unknown option --compact " + RAW, 2),
                "sess-a"),
            item_completed(command_item(
                "clash", ["python", "one.py"], "boom one " + RAW, 1), "sess-a"),
            item_completed(command_item(
                "clash", ["python", "two.py"], "boom two " + RAW, 1), "sess-a"),
            item_completed(command_item(
                "clash", ["python", "one.py"], "boom one " + RAW, 1), "sess-a"),
            item_completed(command_item(
                "after", ["python", "after.py"], "boom after " + RAW, 1), "sess-a"),
            item_completed(command_item(
                "dup", ["t-jira", "--compact"], "unknown option --compact " + RAW, 2),
                "sess-b"),
        ]
        rows = inner.project_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(rows, [
            row("sess-a", "jira-compact"),
            row("sess-a", "generic"),
            row("sess-b", "jira-compact"),
        ])
        self.assertNotIn(RAW, json.dumps(rows))

    def test_cli_multiple_files_emits_only_json_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "one.jsonl"
            second = Path(tmp) / "two.json"
            first.write_text("\n".join(map(json.dumps, [
                session_meta("file-meta-" + RAW),
                item_completed(command_item(
                    "c1", ["t-lan", "status"], "operation timed out " + RAW, 1),
                    "cli-thread-" + RAW),
            ])) + "\n", encoding="utf-8")
            second.write_text(json.dumps([
                session_meta("file2-meta-" + RAW),
                item_completed(mcp_item(
                    "m1", result_text="unknown command: diag " + RAW)),
            ]), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(Path(inner.__file__)), str(first), str(second)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(json.loads(proc.stdout), [
            row("cli-thread-" + RAW, "generic"),
            row("file2-meta-" + RAW, "missing-command"),
        ])
        self.assertNotIn(RAW, proc.stdout)

    def test_cli_missing_file_is_an_error_without_raw_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / ("missing-" + RAW + ".jsonl")
            proc = subprocess.run(
                [sys.executable, str(Path(inner.__file__)), str(missing)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("cannot read input: FileNotFoundError", proc.stderr)
        self.assertNotIn(RAW, proc.stderr)


if __name__ == "__main__":
    unittest.main()
