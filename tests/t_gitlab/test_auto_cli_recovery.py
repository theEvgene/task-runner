"""Offline end-to-end auto-merge CLI regression tests.

Covers agent-first JSONL logging, bridge-free plans for every action, and
interrupted recovery without duplicate control calls. Secret redaction and
structured unknown versus verified results live in test_auto_redaction.py.
No live calls are made.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from .auto_cli_fixtures import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, LOG_SCHEMA_VERSION, SCHEMA_VERSION, StateStore, _cli, _read_log
else:
    from auto_cli_fixtures import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, LOG_SCHEMA_VERSION, SCHEMA_VERSION, StateStore, _cli, _read_log

MR_URL = "https://gitlab.example/group/project/-/merge_requests/7"


class AutoMergeCliLoggingAndPlanTests(unittest.TestCase):
    def test_agent_first_logging_writes_one_structured_record_per_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            calls: list[tuple[str, dict]] = []

            def control(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                return {"ok": True, "action": action, "result": {"count": 1}}, EXIT_OK

            with mock.patch("t_gitlab.auto_runtime.control", new=control):
                code, out, _ = _cli([
                    "auto-merge", "enable", "--host", "GitLab.Example", "--project", "group/proj",
                    "--target-branch", "main", "--op-id", "am-log-1", *common,
                ])
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(out["op_id"], "am-log-1")
            self.assertEqual(len(calls), 1)
            events = _read_log(log_path)
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["schema"], LOG_SCHEMA_VERSION)
            self.assertEqual(event["command"], "auto-merge")
            self.assertEqual(event["mode"], "lenovo-local")
            self.assertEqual(event["status"], "ok")
            self.assertEqual(event["exit_code"], EXIT_OK)
            self.assertIsNone(event["error_code"])
            self.assertEqual(event["target"], "group/proj")
            self.assertIsInstance(event["duration_ms"], int)
            self.assertEqual(event["args"], {
                "action": "enable", "host": "gitlab.example", "project": "group/proj",
                "target_branch": "main", "observe_only": False, "resolve_discussions": False,
            })
            self.assertEqual(event["op_id"], "am-log-1")

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("validation must not call runtime")):
                code_v, out_v, _ = _cli([
                    "auto-merge", "enable", "--host", "bad host", "--project", "group/proj",
                    "--op-id", "am-log-2", *common,
                ])
            self.assertEqual(code_v, EXIT_INVALID, out_v)
            self.assertEqual(out_v["error"]["code"], "invalid_host")
            events = _read_log(log_path)
            self.assertEqual(len(events), 2)
            invalid = events[1]
            self.assertEqual(
                (invalid["schema"], invalid["command"], invalid["op_id"], invalid["status"],
                 invalid["exit_code"], invalid["error_code"], invalid["args"]),
                (LOG_SCHEMA_VERSION, "auto-merge", "am-log-2", "error", EXIT_INVALID, "invalid_host", {}),
            )

            code_p, out_p, _ = _cli(["auto-merge", "history", "--limit", "not-an-int", *common])
            self.assertEqual(code_p, EXIT_INVALID, out_p)
            self.assertEqual(out_p["error"]["code"], "invalid_cli_args")
            events = _read_log(log_path)
            self.assertEqual(len(events), 3)
            parse_error = events[2]
            self.assertEqual(
                (parse_error["schema"], parse_error["command"], parse_error["mode"],
                 parse_error["op_id"], parse_error["status"], parse_error["exit_code"],
                 parse_error["error_code"], parse_error["args"]),
                (LOG_SCHEMA_VERSION, "auto-merge", "auto", out_p["op_id"], "error",
                 EXIT_INVALID, "invalid_cli_args", {}),
            )

    def test_plan_without_bridge_covers_every_action_and_creates_no_state(self) -> None:
        cases = [
            (
                ["enable", "--host", "GitLab.Example", "--project", "group/proj", "--target-branch", "main", "--observe-only"],
                {"action": "enable", "host": "gitlab.example", "project": "group/proj",
                 "target_branch": "main", "observe_only": True, "resolve_discussions": False},
            ),
            (["disable"], {"action": "disable"}),
            (["status"], {"action": "status"}),
            (["list"], {"action": "list"}),
            (["history", "--limit", "20"], {"action": "history", "limit": 20}),
            (["exclude", "--url", MR_URL], {"action": "exclude", "url": MR_URL}),
            (["include", "--url", "https://GITLAB.example/group/proj/-/merge_requests/7/"],
             {"action": "include", "url": "https://gitlab.example/group/proj/-/merge_requests/7"}),
            (["sync"], {"action": "sync"}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--state-dir", str(state_dir), "--log-file", str(log_path)]
            expected_events = 0
            with mock.patch.dict(os.environ, {"USERPROFILE": str(fake_home), "HOME": str(fake_home)}, clear=False), \
                    mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("plan must not dispatch")), \
                    mock.patch("t_gitlab.cli.execute_local", side_effect=AssertionError("plan must not run locally")), \
                    mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("plan must not load runtime")), \
                    mock.patch("t_gitlab.gitlab_client.GitLabClient._run_subprocess", side_effect=AssertionError("plan must not call GitLab")):
                for action_argv, expected in cases:
                    for flag in ("--plan", "--dry-run"):
                        with self.subTest(action=action_argv[0], flag=flag):
                            code, out, _ = _cli(["auto-merge", *action_argv, flag, *common])
                            self.assertEqual(code, EXIT_OK, out)
                            self.assertEqual(
                                {k: out[k] for k in ("schema", "ok", "planned", "command", "action",
                                                     "mode", "validated_params", "next_actions")},
                                {"schema": SCHEMA_VERSION, "ok": True, "planned": True,
                                 "command": "auto-merge", "action": action_argv[0], "mode": "bridge",
                                 "validated_params": expected, "next_actions": []},
                            )
                            expected_events += 1
                            events = _read_log(log_path)
                            self.assertEqual(len(events), expected_events)
                            event = events[-1]
                            self.assertEqual(
                                (event["schema"], event["command"], event["mode"], event["op_id"],
                                 event["status"], event["exit_code"], event["args"]),
                                (LOG_SCHEMA_VERSION, "auto-merge", "bridge", out["op_id"], "ok", EXIT_OK, expected),
                            )
                            self.assertFalse(state_dir.exists(), "planning must not create state")
            self.assertFalse(state_dir.exists())


class AutoMergeInterruptedRecoveryTests(unittest.TestCase):
    def test_interrupted_operation_requires_recovery_and_never_duplicates_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir, log_path = root / "state", root / "log.jsonl"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            argv = [
                "auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                "--op-id", "am-interrupted-1", *common,
            ]
            calls: list[tuple[str, dict]] = []

            def crash(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                raise KeyboardInterrupt()

            with mock.patch("t_gitlab.auto_runtime.control", new=crash):
                with self.assertRaises(KeyboardInterrupt):
                    _cli(argv)
            self.assertEqual(len(calls), 1)
            stored = StateStore(state_dir).get_operation("am-interrupted-1")
            self.assertEqual(stored["status"], "in_progress")
            self.assertEqual(stored["command"], "auto-merge")
            self.assertEqual(stored["params"], {
                "action": "enable", "host": "gitlab.example", "project": "group/proj",
                "observe_only": False, "resolve_discussions": False,
            })
            self.assertNotIn("result", stored)

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("recovery must not call control")):
                code, out, _ = _cli(argv)
            self.assertEqual(code, EXIT_UNKNOWN, out)
            self.assertEqual(out["error"]["code"], "auto_merge_recovery_required")
            self.assertEqual(out["op_id"], "am-interrupted-1")
            self.assertIn("refusing a duplicate control call", out["error"]["message"])
            self.assertIn("t-gitlab status --op-id am-interrupted-1", out["error"]["hint"])
            self.assertEqual(len(calls), 1)

            recorded = StateStore(state_dir).get_operation("am-interrupted-1")
            self.assertEqual(recorded["status"], "unknown")
            self.assertEqual(recorded["error_code"], "auto_merge_recovery_required")
            self.assertNotIn("result", recorded)

            code_s, status, _ = _cli(["status", "--op-id", "am-interrupted-1", *common])
            self.assertEqual(code_s, EXIT_UNKNOWN, status)
            self.assertFalse(status["ok"])
            self.assertEqual(status["operation"]["status"], "unknown")
            self.assertEqual(status["operation"]["error_code"], "auto_merge_recovery_required")
            resume = [action for action in status["next_actions"] if action["kind"] == "resume"]
            self.assertEqual(len(resume), 1)
            self.assertIn("t-gitlab resume --op-id am-interrupted-1", resume[0]["command"])
            self.assertEqual(len(calls), 1)

            retry_events = [
                event for event in _read_log(log_path)
                if event["op_id"] == "am-interrupted-1" and event["command"] == "auto-merge"
            ]
            self.assertEqual(len(retry_events), 1)
            self.assertEqual(
                (retry_events[0]["status"], retry_events[0]["exit_code"], retry_events[0]["error_code"]),
                ("error", EXIT_UNKNOWN, "auto_merge_recovery_required"),
            )


if __name__ == "__main__":
    unittest.main()
