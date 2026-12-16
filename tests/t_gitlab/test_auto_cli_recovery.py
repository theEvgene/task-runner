"""Offline end-to-end auto-merge CLI regression tests.

Covers agent-first JSONL logging, bridge-free plans for every action,
interrupted recovery without duplicate control calls, secret redaction, and
structured unknown versus verified results. No live calls are made.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab import LOG_SCHEMA_VERSION, SCHEMA_VERSION  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

MR_URL = "https://gitlab.example/group/project/-/merge_requests/7"


def _cli(argv: list[str]) -> tuple[int, dict, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    text = buf.getvalue()
    return code, json.loads(text.strip()), text


def _read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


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


class AutoMergeRedactionAndResultTests(unittest.TestCase):
    def test_sensitive_values_are_redacted_from_cli_output_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            token = "glpat-abcdef1234567890"

            code, out, stdout = _cli([
                "auto-merge", "enable", "--host", f"{token} bad host", "--project", "group/proj",
                "--op-id", "am-redact-1", *common,
            ])
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "invalid_host")
            self.assertNotIn(token, stdout)
            self.assertIn("<redacted-token>", out["error"]["message"])
            self.assertNotIn(token, log_path.read_text(encoding="utf-8"))
            events = _read_log(log_path)
            self.assertEqual(len(events), 1)
            self.assertEqual((events[0]["error_code"], events[0]["args"]), ("invalid_host", {}))

            calls: list[str] = []

            def control(action: str, params: dict) -> tuple[dict, int]:
                calls.append(action)
                return {"ok": True, "action": action, "result": {"count": 1}}, EXIT_OK

            with mock.patch("t_gitlab.auto_runtime.control", new=control):
                code_ok, out_ok, stdout_ok = _cli([
                    "auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                    "--target-branch", f"release/{token}", "--op-id", "am-redact-2", *common,
                ])
            self.assertEqual(code_ok, EXIT_OK, out_ok)
            self.assertEqual(calls, ["enable"])
            self.assertNotIn(token, stdout_ok)
            self.assertNotIn(token, log_path.read_text(encoding="utf-8"))
            events = _read_log(log_path)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[1]["op_id"], "am-redact-2")
            self.assertEqual(events[1]["args"]["target_branch"], "release/<redacted-token>")

    def test_unknown_result_is_cached_and_replayed_without_duplicate_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            argv = ["auto-merge", "sync", "--op-id", "am-unknown-1", *common]
            calls: list[str] = []

            def unknown_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append(action)
                return {
                    "ok": False,
                    "action": action,
                    "error": {"code": "auto_merge_tick_timeout", "message": "runtime outcome unknown"},
                    "result": {"status": "unknown"},
                }, EXIT_UNKNOWN

            with mock.patch("t_gitlab.auto_runtime.control", new=unknown_control):
                code, out, _ = _cli(argv)
            self.assertEqual(code, EXIT_UNKNOWN, out)
            self.assertEqual(
                (out["ok"], out["op_id"], out["action"], out["error"]["code"], out["result"]),
                (False, "am-unknown-1", "sync", "auto_merge_tick_timeout", {"status": "unknown"}),
            )
            self.assertEqual(calls, ["sync"])
            stored = StateStore(state_dir).get_operation("am-unknown-1")
            self.assertEqual(
                (stored["status"], stored["exit_code"], stored["result_summary"], stored["original_could_run"]),
                ("unknown", EXIT_UNKNOWN, {"ok": False, "exit_code": EXIT_UNKNOWN}, True),
            )

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("unknown replay must not call control")):
                code_r, replay, _ = _cli(argv)
            self.assertEqual(code_r, EXIT_UNKNOWN, replay)
            self.assertEqual(replay, out)
            self.assertNotIn("reconciled", replay)
            self.assertEqual(calls, ["sync"])
            self.assertEqual(StateStore(state_dir).get_operation("am-unknown-1")["status"], "unknown")

            code_s, status, _ = _cli(["status", "--op-id", "am-unknown-1", *common])
            self.assertEqual(code_s, EXIT_UNKNOWN, status)
            self.assertFalse(status["ok"])
            self.assertEqual(status["operation"]["status"], "unknown")
            resume = [action for action in status["next_actions"] if action["kind"] == "resume"]
            self.assertEqual(len(resume), 1)
            self.assertIn("t-gitlab resume --op-id am-unknown-1", resume[0]["command"])
            self.assertEqual(calls, ["sync"])

            events = [event for event in _read_log(log_path) if event["op_id"] == "am-unknown-1"]
            self.assertEqual([event["exit_code"] for event in events], [EXIT_UNKNOWN] * 3)
            self.assertEqual([event["status"] for event in events], ["error"] * 3)

    def test_verified_result_is_completed_and_reconciled_without_duplicate_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            argv = ["auto-merge", "sync", "--op-id", "am-verified-1", *common]
            calls: list[str] = []
            result = {"verified": True, "merged": ["group/proj!1"]}

            def verified_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append(action)
                return {"ok": True, "action": "sync", "result": dict(result)}, EXIT_OK

            with mock.patch("t_gitlab.auto_runtime.control", new=verified_control):
                code, out, _ = _cli(argv)
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(
                (out["ok"], out["op_id"], out["result"], out["schema"], out["command"]),
                (True, "am-verified-1", result, SCHEMA_VERSION, "auto-merge"),
            )
            self.assertEqual(calls, ["sync"])
            stored = StateStore(state_dir).get_operation("am-verified-1")
            self.assertEqual(
                (stored["status"], stored["exit_code"], stored["result_summary"], stored["original_could_run"]),
                ("completed", EXIT_OK, {"ok": True, "exit_code": EXIT_OK}, False),
            )

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("verified replay must not call control")):
                code_r, replay, _ = _cli(argv)
            self.assertEqual(code_r, EXIT_OK, replay)
            self.assertEqual(
                (replay["reconciled"], replay["ok"], replay["op_id"], replay["result"]),
                (True, True, "am-verified-1", result),
            )
            self.assertEqual(calls, ["sync"])
            self.assertEqual(StateStore(state_dir).get_operation("am-verified-1")["status"], "completed")

            code_s, status, _ = _cli(["status", "--op-id", "am-verified-1", *common])
            self.assertEqual(code_s, EXIT_OK, status)
            self.assertTrue(status["ok"])
            self.assertEqual((status["operation"]["status"], status["next_actions"]), ("completed", []))
            self.assertEqual(calls, ["sync"])

            events = [event for event in _read_log(log_path) if event["op_id"] == "am-verified-1"]
            self.assertEqual([event["exit_code"] for event in events], [EXIT_OK] * 3)
            self.assertEqual([event["status"] for event in events], ["ok"] * 3)

    def test_nested_runtime_error_result_secrets_are_redacted_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            argv = ["auto-merge", "disable", "--op-id", "am-runtime-redact", *common]
            token = "glpat-ABCDEFGHIJKLMNOP1234"
            api_key = "super-secret-key"
            bearer = "abcdefghijklmnop"
            calls: list[str] = []

            def failing_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append(action)
                payload = TGitlabError(
                    "runtime_failed",
                    f"auth {token}",
                    exit_code=1,
                    hint=f"Authorization: Bearer {bearer}",
                    details={
                        "api_key": api_key,
                        "note": f"password={token}",
                        "nested": [{"access_token": api_key}, f"Bearer {bearer}"],
                    },
                ).to_dict()
                payload["action"] = action
                return payload, 1

            with mock.patch("t_gitlab.auto_runtime.control", new=failing_control):
                code, out, stdout = _cli(argv)
            self.assertEqual(code, 1, out)
            self.assertEqual(calls, ["disable"])
            self.assertEqual(out["error"]["code"], "runtime_failed")
            self.assertEqual(out["error"]["details"]["api_key"], "<redacted>")
            self.assertEqual(out["error"]["details"]["note"], "password=<redacted>")
            self.assertEqual(out["error"]["details"]["nested"][0], {"access_token": "<redacted>"})
            state_text = (state_dir / "t-gitlab-state.json").read_text(encoding="utf-8")
            log_text = log_path.read_text(encoding="utf-8")
            for secret in (token, api_key, bearer):
                self.assertNotIn(secret, stdout)
                self.assertNotIn(secret, state_text)
                self.assertNotIn(secret, log_text)
            stored = StateStore(state_dir).get_operation("am-runtime-redact")
            self.assertEqual(stored["status"], "blocked")
            self.assertEqual(stored["result"]["error"]["details"]["api_key"], "<redacted>")

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("replay must not call control")):
                code_r, replay, replay_stdout = _cli(argv)
            self.assertEqual(code_r, 1, replay)
            self.assertEqual(replay, {**out, "op_id": "am-runtime-redact"})
            self.assertNotIn("reconciled", replay)
            self.assertEqual(calls, ["disable"])
            for secret in (token, api_key, bearer):
                self.assertNotIn(secret, replay_stdout)

    def test_unexpected_control_exception_is_sanitized_unknown_without_duplicate_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path, state_dir = root / "log.jsonl", root / "state"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_path)]
            argv = ["auto-merge", "sync", "--op-id", "am-runtime-crash", *common]
            token = "glpat-CRASHCRASHCRASH1234"
            secret_password = "topseat-password-value"
            calls: list[str] = []

            def crashing_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append(action)
                raise RuntimeError(f"unexpected auth {token} password={secret_password}")

            with mock.patch("t_gitlab.auto_runtime.control", new=crashing_control):
                code, out, stdout = _cli(argv)
            self.assertEqual(code, EXIT_UNKNOWN, out)
            self.assertNotEqual(code, EXIT_OK)
            self.assertEqual(calls, ["sync"])
            self.assertEqual(
                (out["ok"], out["schema"], out["command"], out["action"], out["op_id"]),
                (False, SCHEMA_VERSION, "auto-merge", "sync", "am-runtime-crash"),
            )
            self.assertEqual(out["error"]["code"], "auto_runtime_error")
            self.assertIn("failed unexpectedly", out["error"]["message"])
            self.assertEqual(out["error"]["details"], {})

            stored = StateStore(state_dir).get_operation("am-runtime-crash")
            self.assertEqual(
                (stored["status"], stored["exit_code"], stored["error_code"], stored["original_could_run"]),
                ("unknown", EXIT_UNKNOWN, "auto_runtime_error", True),
            )
            self.assertEqual(stored["result"]["error"]["code"], "auto_runtime_error")
            state_text = (state_dir / "t-gitlab-state.json").read_text(encoding="utf-8")
            log_text = log_path.read_text(encoding="utf-8")
            for secret in (token, secret_password):
                self.assertNotIn(secret, stdout)
                self.assertNotIn(secret, state_text)
                self.assertNotIn(secret, log_text)

            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("unknown replay must not call control")):
                code_r, replay, _ = _cli(argv)
            self.assertEqual(code_r, EXIT_UNKNOWN, replay)
            self.assertEqual(replay, out)
            self.assertNotIn("reconciled", replay)
            self.assertEqual(calls, ["sync"])
            self.assertEqual(StateStore(state_dir).get_operation("am-runtime-crash")["status"], "unknown")

            code_s, status, _ = _cli(["status", "--op-id", "am-runtime-crash", *common])
            self.assertEqual(code_s, EXIT_UNKNOWN, status)
            self.assertFalse(status["ok"])
            self.assertEqual(status["operation"]["status"], "unknown")
            self.assertEqual(calls, ["sync"])
            events = [event for event in _read_log(log_path) if event["op_id"] == "am-runtime-crash"]
            self.assertEqual([event["exit_code"] for event in events], [EXIT_UNKNOWN] * 3)
            self.assertEqual([event["status"] for event in events], ["error"] * 3)
            for secret in (token, secret_password):
                self.assertNotIn(secret, log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
