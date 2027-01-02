import hashlib
import json
import unittest

import collect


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


class CollectBoundary(unittest.TestCase):
    def test_empty_session_meta_clears_context_and_pending_calls(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("c", "t-jira --compact"),
            {"type": "session_meta", "payload": {}},
            response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_empty_thread_started_clears_context_and_pending_calls(self):
        lines = [
            {"type": "thread.started", "thread_id": "session-a"},
            response_call("c", "t-jira --compact"),
            {"type": "thread.started"},
            response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_boundaries_flush_valid_pairs_across_multiple_sessions_in_order(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-a"}},
            response_call("a", "t-jira --compact"),
            response_output("a", "Process exited with code 2\nOutput:\nunknown --compact"),
            {"type": "thread.started", "thread_id": "session-b"},
            response_call("b", "t-lan run --timeout-seconds 5"),
            response_output("b", "Exit code: 1\nOutput:\ntimed out"),
            {"type": "session_meta", "payload": {"id": "session-c"}},
            response_call("c", "t-lan missing"),
            response_output("c", "Exit code: 1\nOutput:\nUnknown command: missing"),
        ]
        self.assertEqual(collect_lines(lines), [
            {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("session-b"), "kind": "lan-timeout", "source": "codex",
             "critical": False, "regression": False},
            {"session": digest("session-c"), "kind": "missing-command", "source": "codex",
             "critical": False, "regression": False},
        ])

    def test_empty_boundaries_keep_completed_pairs(self):
        for boundary in ({"type": "session_meta", "payload": {}}, {"type": "thread.started"}):
            lines = [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                response_call("a", "t-jira --compact"),
                response_output("a", "Process exited with code 2\nOutput:\nunknown --compact"),
                boundary,
            ]
            self.assertEqual(collect_lines(lines), [
                {"session": digest("session-a"), "kind": "jira-compact", "source": "codex",
                 "critical": False, "regression": False},
            ])

    def test_pending_calls_do_not_cross_boundaries(self):
        boundaries = (
            {"type": "session_meta", "payload": {}},
            {"type": "thread.started"},
            {"type": "session_meta", "payload": {"id": "session-b"}},
        )
        for boundary in boundaries:
            lines = [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                response_call("c", "t-jira --compact"),
                boundary,
                {**response_output("c", "Process exited with code 2\nOutput:\nunknown --compact"),
                 "session_id": "session-a"},
            ]
            self.assertEqual(collect_lines(lines), [])

    def test_explicit_classified_events_keep_specific_labels(self):
        lines = [
            {"source": "review", "session": "s-kind", "type": "correction",
             "failure_kind": "lan-timeout", "message": "plain text"},
            {"source": "review", "session": "s-kind", "type": "correction",
             "kind": "jira-compact", "message": "plain text"},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(lines)],
                         ["lan-timeout", "jira-compact"])

    def test_unrelated_compact_and_plain_timeouts_stay_generic(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "session-n"}},
            response_call("curl", "curl https://example.invalid"),
            response_output("curl", "Process exited with code 28\nOutput:\noperation timed out"),
            response_call("json", "python json_tool.py --compact"),
            response_output("json", "Process exited with code 2\nOutput:\nunknown flag --compact"),
            response_call("lan-runtime", "t-lan status --wait 5"),
            response_output("lan-runtime", "Exit code: 1\nOutput:\ntimed out after 5s"),
            response_call("lan-flag", "t-lan run --timeout-seconds 5"),
            response_output("lan-flag", "Exit code: 1\nOutput:\ntimed out after 5s"),
            {"source": "review", "session": "session-n", "type": "review_finding",
             "comment": "JSON --compact failure"},
            {"source": "review", "session": "session-n", "type": "correction",
             "kind": "timeout", "text": "operation timed out"},
            {"source": "review", "session": "session-n", "type": "correction",
             "kind": "jira", "text": "Jira issue was updated"},
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows],
                         ["generic", "generic", "generic", "lan-timeout",
                          "generic", "generic", "generic"])
        self.assertEqual([row["source"] for row in rows],
                         ["codex", "codex", "codex", "codex", "review", "review", "review"])
        self.assertTrue(all(row["session"] == digest("session-n") for row in rows))

    def test_explicit_no_findings_and_success_override_feedback_and_labels(self):
        lines = [
            {"source": "review", "session": "rev", "type": "no_findings",
             "feedback": "No findings. curl timed out --compact"},
            {"source": "review", "session": "rev", "type": "review_no_findings",
             "feedback": "No findings", "failure_kind": "jira-compact"},
            {"source": "user", "session": "user-s", "type": "correction",
             "status": "success", "feedback": "failed --compact",
             "failure_kind": "lan-timeout"},
            {"source": "user", "session": "user-s", "type": "success",
             "failure_kind": "jira-compact", "feedback": "No findings"},
            {"source": "review", "session": "rev", "feedback": "Something to consider"},
            {"source": "review", "session": "rev", "type": "feedback", "feedback": "Looks good"},
            {"source": "review", "session": "rev", "type": "correction",
             "labels": ["no-findings"], "feedback": "curl timed out --compact",
             "failure_kind": "lan-timeout"},
            {"source": "user", "session": "user-s", "type": "correction",
             "labels": ["success"], "feedback": "failed --compact",
             "failure_kind": "jira-compact"},
        ]
        self.assertEqual(collect_lines(lines), [])

    def test_only_allowlisted_invocation_origins_classify(self):
        nested_lines = [
            {"type": "session_meta", "payload": {"id": "s-origin"}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "echo hello",
                "aggregated_output": "hello", "exit_code": 1,
                "result": {"command": "t-jira --compact"},
                "output": {"cmd": "t-lan run --timeout-seconds 5"},
                "metadata": {"command": ["t-jira", "--compact"]}}},
            response_call("nested", "echo hello"),
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "nested",
                "output": "Process exited with code 2\nOutput:\nfailed",
                "result": {"command": "t-jira --compact"}}},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(nested_lines)],
                         ["generic", "generic"])
        conflict_lines = [
            {"type": "session_meta", "payload": {"id": "s-origin"}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "cmd": "t-lan run --timeout-seconds 5",
                "aggregated_output": "failed", "exit_code": 1}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "arguments": json.dumps({"cmd": "echo hello"}),
                "aggregated_output": "failed", "exit_code": 1}},
            {"source": "review", "session": "s-origin", "type": "correction",
             "command": "t-jira --compact", "cmd": "t-lan run --timeout-seconds 5",
             "message": "conflict"},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(conflict_lines)],
                         ["generic", "generic", "generic"])
        positive_lines = [
            {"type": "session_meta", "payload": {"id": "s-origin"}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "result": {"command": "t-lan run --timeout-seconds 5"},
                "aggregated_output": "failed", "exit_code": 1}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "t-jira --compact",
                "arguments": json.dumps({"cmd": "t-jira read --compact"}),
                "aggregated_output": "failed", "exit_code": 1}},
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": "dict-args",
                "arguments": {"cmd": ["t-lan", "run", "--timeout-seconds", "5"]}}},
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "dict-args",
                "output": "Exit code: 1\nOutput:\ntimed out"}},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(positive_lines)],
                         ["jira-compact", "jira-compact", "lan-timeout"])

    def test_no_findings_label_is_not_positive_evidence(self):
        lines = [
            {"source": "review", "session": "reviewer-a", "type": "no_findings",
             "message": "No findings; --compact handled"},
            {"source": "review", "session": "reviewer-a", "type": "review_no_findings",
             "comment": "no findings reported"},
            {"source": "review", "session": "reviewer-a", "type": "review_finding",
             "comment": "t-jira --compact unsupported"},
        ]
        self.assertEqual(collect_lines(lines), [{
            "session": digest("reviewer-a"), "kind": "generic", "source": "review",
            "critical": False, "regression": False,
        }])

    def test_ambiguous_or_non_exact_commands_stay_generic(self):
        commands = [
            "t-jira read X && json-tool --compact",
            "t-lan status; other --timeout-seconds 5",
            'echo "t-jira --compact"',
            "echo 't-lan --timeout-seconds 5'",
            "t-jira --compact-output",
            "t-lan --timeout-seconds-extra 5",
            "t-jira2 --compact",
            "my-t-lan --timeout-seconds 5",
            "python t-jira --compact",
            "/usr/bin/t-jira --compact",
            '"t-jira --compact"',
            "python failing.py --compact",
        ]
        for command in commands:
            lines = [
                {"type": "session_meta", "payload": {"id": "s-ambiguous"}},
                response_call("c", command),
                response_output("c", "Exit code: 2\nOutput:\nt-jira --compact t-lan --timeout-seconds 5"),
            ]
            self.assertEqual(collect_lines(lines), [{
                "session": digest("s-ambiguous"), "kind": "generic", "source": "codex",
                "critical": False, "regression": False,
            }], command)
        argv_lines = [
            {"type": "session_meta", "payload": {"id": "s-ambiguous"}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": ["t-jira-cli", "--compact"],
                "aggregated_output": "unknown option", "exit_code": 2}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": ["sh", "-c", "t-jira --compact"],
                "aggregated_output": "unknown option", "exit_code": 2}},
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": ["t-lan", "run", "--timeout-seconds-x", "5"],
                "aggregated_output": "timed out", "exit_code": 1}},
        ]
        self.assertEqual([row["kind"] for row in collect_lines(argv_lines)],
                         ["generic", "generic", "generic"])

    def test_exact_argv_lists_and_simple_cmd_strings_match(self):
        lines = [
            {"type": "session_meta", "payload": {"id": "s-argv"}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": ["t-jira", "read-fields", "--compact"],
                "aggregated_output": "unknown --compact", "exit_code": 2}},
            {"type": "item.completed", "item": {
                "type": "command_execution",
                "command": ["t-lan", "run", "--timeout-seconds", "5"],
                "aggregated_output": "timed out", "exit_code": 1}},
            response_call("jira", "t-jira read-fields --compact"),
            response_output("jira", "Exit code: 2\nOutput:\nunknown --compact"),
            response_call("lan", "t-lan run --timeout-seconds 5"),
            response_output("lan", "Exit code: 1\nOutput:\ntimed out"),
            response_call("quoted-arg", 't-jira --issue "X Y" --compact'),
            response_output("quoted-arg", "Exit code: 2\nOutput:\nunknown"),
            {"source": "review", "session": "s-argv", "type": "correction",
             "command": ["t-jira", "--compact"], "message": "argv correction"},
            {"source": "review", "session": "s-argv", "type": "correction",
             "cmd": "t-lan run --timeout-seconds 5", "message": "cmd correction"},
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows],
                         ["jira-compact", "lan-timeout", "jira-compact",
                          "lan-timeout", "jira-compact", "jira-compact", "lan-timeout"])
        self.assertEqual([row["source"] for row in rows],
                         ["codex", "codex", "codex", "codex", "codex", "review", "review"])

    def test_comments_and_end_of_options_in_strings_and_argv(self):
        commands = [
            ("t-jira read X # --compact", "generic"),
            ("t-lan status # --timeout-seconds 5", "generic"),
            ("t-jira read X #--compact", "generic"),
            ("t-jira read X --compact # ignored", "jira-compact"),
            ('t-jira read "# note" --compact', "jira-compact"),
            ("t-lan run --timeout-seconds 5 # ignored", "lan-timeout"),
            ("t-jira read -- --compact", "generic"),
            ("t-lan run -- --timeout-seconds 5", "generic"),
            ("t-jira --compact -- ignored", "jira-compact"),
            ("t-lan --timeout-seconds 5 -- --compact", "lan-timeout"),
            ("t-jira --compact # comment\nother-tool", "generic"),
            ("t-jira --compact # comment\r\nother-tool", "generic"),
            ("t-lan run --timeout-seconds 5 # note\nother-tool", "generic"),
            ("t-jira --compact # semi ; other-tool", "jira-compact"),
            ("t-jira --compact # 'unclosed", "jira-compact"),
            ("# t-jira --compact", "generic"),
            ("t-jira read X \\# --compact", "jira-compact"),
            ("t-jira --compact && t-lan --timeout-seconds 5", "generic"),
            ("t-jira --compact | t-lan --timeout-seconds 5", "generic"),
            ("t-jira read $(echo X) --compact", "generic"),
            ('t-jira read "X;Y" --compact', "generic"),
            ("t-jira read 'X && Y' --compact", "generic"),
            ("t-jira --compact # first # second", "jira-compact"),
            ("t-jira --compact -- # ignored", "jira-compact"),
            ("t-jira read -- --compact # ignored", "generic"),
            ("t-lan --timeout-seconds 5 -- # ignored", "lan-timeout"),
            ("t-lan run -- --timeout-seconds 5 # ignored", "generic"),
            ("t-jira --compact 2>&1", "generic"),
        ]
        lines = [{"type": "session_meta", "payload": {"id": "s-shell"}}]
        for index, (command, _) in enumerate(commands):
            call_id = f"c{index}"
            lines.append(response_call(call_id, command))
            lines.append(response_output(call_id, "Exit code: 2\nOutput:\nfailed"))
        argv_commands = [
            (["t-jira", "read", "--", "--compact"], "generic"),
            (["t-lan", "run", "--", "--timeout-seconds", "5"], "generic"),
            (["t-jira", "read", "X", "#", "--compact"], "generic"),
            (["t-jira", "--compact", "--", "ignored"], "jira-compact"),
            (["t-lan", "--timeout-seconds", "5", "--", "ignored"], "lan-timeout"),
            (["t-lan", "run", "#note", "--timeout-seconds", "5"], "generic"),
            (["t-jira", "--compact", "#", "ignored"], "jira-compact"),
            (["sh", "-c", "t-jira --compact"], "generic"),
        ]
        for index, (command, _) in enumerate(argv_commands):
            lines.append({"type": "item.completed", "item": {
                "type": "command_execution", "command": command,
                "aggregated_output": "failed", "exit_code": 2}})
        expected = [kind for _, kind in commands] + [kind for _, kind in argv_commands]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows], expected)
        self.assertTrue(all(row["session"] == digest("s-shell") for row in rows))

    def test_paired_output_never_attributes_invocation(self):
        def labeled_call(call_id, command, label):
            call = response_call(call_id, command)
            call["payload"]["failure_kind"] = label
            return call

        def output_with(call_id, **extra):
            out = response_output(call_id, "Exit code: 1\nOutput:\nfailed")
            out["payload"].update(extra)
            return out

        args_jira = json.dumps({"cmd": "t-jira --compact"})
        args_lan = json.dumps({"cmd": "t-lan --timeout-seconds 1"})
        lines = [
            {"type": "session_meta", "payload": {"id": "s-pair"}},
            response_call("repro", "t-jira --compact"),
            output_with("repro", arguments=args_lan),
            response_call("lan-args", "t-lan run --timeout-seconds 5"),
            output_with("lan-args", arguments={"cmd": ["t-jira", "--compact"]}),
            response_call("generic-args-json", "echo hello"),
            output_with("generic-args-json", arguments=args_jira),
            response_call("generic-args-dict", "echo hello"),
            output_with("generic-args-dict", arguments={"cmd": ["t-lan", "run"]}),
            response_call("generic-command", "echo hello"),
            output_with("generic-command", command="t-jira --compact"),
            response_call("generic-cmd", "echo hello"),
            output_with("generic-cmd", cmd=["t-lan", "run", "--timeout-seconds", "5"]),
            response_call("generic-argv", "echo hello"),
            output_with("generic-argv", argv=["t-jira", "--compact"]),
            response_call("generic-label", "echo hello"),
            output_with("generic-label", failure_kind="jira-compact"),
            response_call("generic-text", "echo hello"),
            {**response_output("generic-text", "Exit code: 1\nOutput:\nt-jira --compact "
                              "t-lan --timeout-seconds 5\nfailed")},
            response_call("diagnostic", "echo hello"),
            response_output("diagnostic", "Exit code: 2\nOutput:\nUnknown command: nope"),
            labeled_call("call-label", "echo hello", "lan-timeout"),
            output_with("call-label", failure_kind="jira-compact"),
            response_call("call-command", "t-jira --compact"),
            output_with("call-command", command="t-lan run --timeout-seconds 5"),
            response_call("lan-call", "t-lan --timeout-seconds 5"),
            output_with("lan-call", failure_kind="jira-compact"),
        ]
        rows = collect_lines(lines)
        self.assertEqual([row["kind"] for row in rows], [
            "jira-compact", "lan-timeout", "generic", "generic", "generic",
            "generic", "generic", "generic", "generic", "missing-command",
            "lan-timeout", "jira-compact", "lan-timeout",
        ])
        self.assertTrue(all(row["session"] == digest("s-pair") for row in rows))


if __name__ == "__main__":
    unittest.main()
