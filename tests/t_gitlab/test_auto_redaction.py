"""Offline auto-merge CLI redaction and structured result regression tests.

Covers secret redaction from CLI output, JSONL logs and state, structured
unknown versus verified results with duplicate-free replay, nested runtime
error redaction, and sanitized unexpected control failures. No live calls are
made.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from .auto_cli_fixtures import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, SCHEMA_VERSION, StateStore, TGitlabError, _cli, _read_log
else:
    from auto_cli_fixtures import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, SCHEMA_VERSION, StateStore, TGitlabError, _cli, _read_log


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
