"""Offline regression tests for resuming interrupted Lenovo-local auto-merge ops.

Resume must reconcile an interrupted local control operation read-only: it may
echo a saved deterministic outcome but must never reissue a control call, must
never infer the original outcome from the current runtime state, and must
return a typed unknown with an actionable safe diagnostic instead of endless
resume advice. Bridge-mode records keep the generic queue resume flow. No live
calls are made.
"""

from __future__ import annotations

import argparse
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from .auto_cli_fixtures import EXIT_OK, EXIT_UNKNOWN, SCHEMA_VERSION, StateStore, _cli
else:
    from auto_cli_fixtures import EXIT_OK, EXIT_UNKNOWN, SCHEMA_VERSION, StateStore, _cli
from t_gitlab.models import EXIT_UNKNOWN_MUTATION  # noqa: E402

COMMON = ["--mode", "lenovo-local"]


def _interrupted(self, tmp, *, action_argv, control_exc, op_id):
    """Run one auto-merge control call that dies at the runtime boundary."""
    state_dir, log_path = Path(tmp) / "state", Path(tmp) / "log.jsonl"
    common = [*COMMON, "--state-dir", str(state_dir), "--log-file", str(log_path)]
    with mock.patch("t_gitlab.auto_runtime.control", side_effect=control_exc):
        if isinstance(control_exc, KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _cli(["auto-merge", *action_argv, "--op-id", op_id, *common])
        else:
            code, out, _ = _cli(["auto-merge", *action_argv, "--op-id", op_id, *common])
            self.assertEqual(code, EXIT_UNKNOWN, out)
    return state_dir, common


class AutoMergeResumeUnknownOutcomeTests(unittest.TestCase):
    def test_mutating_unknown_resume_returns_typed_unknown_without_reissue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, common = _interrupted(
                self, tmp, action_argv=["disable"], control_exc=RuntimeError("boom"), op_id="am-res-1",
            )
            calls: list[tuple[str, dict]] = []

            def refusing_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                raise AssertionError("resume must not reissue a control call")

            with mock.patch("t_gitlab.auto_runtime.control", new=refusing_control):
                code, out, _ = _cli(["resume", "--op-id", "am-res-1", *common])
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertEqual(out["command"], "auto-merge")
            self.assertEqual(out["action"], "disable")
            self.assertIsNone(out["applied"])
            self.assertTrue(out["reconciled"])
            error = out["error"]
            self.assertEqual(error["code"], "auto_merge_outcome_unknown")
            self.assertIn("unprovable with read-only recovery", error["message"])
            self.assertIn("t-gitlab auto-merge status", error["hint"])
            self.assertIn("fresh --op-id", error["hint"])
            self.assertNotIn("resume", error["hint"].lower())
            self.assertNotIn("resume", error["message"].lower())
            self.assertEqual(
                error["details"],
                {"action": "disable", "saved_status": "unknown",
                 "original_error_code": "auto_runtime_error", "original_could_run": True},
            )
            self.assertEqual(out["next_actions"], [])
            self.assertEqual(calls, [])
            stored = StateStore(state_dir).get_operation("am-res-1")
            self.assertEqual(stored["status"], "unknown")
            self.assertEqual(stored["error_code"], "auto_runtime_error")

            # The saved unknown outcome still refuses a duplicate control call.
            with mock.patch("t_gitlab.auto_runtime.control", new=refusing_control):
                code2, out2, _ = _cli(["auto-merge", "disable", "--op-id", "am-res-1", *common])
            self.assertEqual(code2, EXIT_UNKNOWN, out2)
            self.assertEqual(calls, [])

    def test_in_progress_resume_returns_typed_unknown_without_reissue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, common = _interrupted(
                self, tmp, action_argv=["enable", "--host", "GitLab.Example", "--project", "group/proj"],
                control_exc=KeyboardInterrupt(), op_id="am-res-2",
            )
            self.assertEqual(
                StateStore(state_dir).get_operation("am-res-2")["status"], "in_progress",
            )
            calls: list[tuple[str, dict]] = []

            def refusing_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                raise AssertionError("resume must not reissue a control call")

            with mock.patch("t_gitlab.auto_runtime.control", new=refusing_control):
                code, out, _ = _cli(["resume", "--op-id", "am-res-2", *common])
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(out["error"]["code"], "auto_merge_outcome_unknown")
            self.assertEqual(out["action"], "enable")
            self.assertEqual(out["target"], "gitlab.example")
            self.assertEqual(out["next_actions"], [])
            self.assertEqual(calls, [])

    def test_observe_only_unknown_resume_keeps_unknown_without_reissue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, common = _interrupted(
                self, tmp, action_argv=["history", "--limit", "5"],
                control_exc=RuntimeError("boom"), op_id="am-res-3",
            )
            calls: list[tuple[str, dict]] = []

            def refusing_control(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                raise AssertionError("resume must not reissue a control call")

            with mock.patch("t_gitlab.auto_runtime.control", new=refusing_control):
                code, out, _ = _cli(["resume", "--op-id", "am-res-3", *common])
            self.assertEqual(code, EXIT_UNKNOWN, out)
            self.assertEqual(out["error"]["code"], "auto_merge_read_unconfirmed")
            self.assertIn("no durable state could have changed", out["error"]["message"])
            self.assertIn("fresh --op-id", out["error"]["hint"])
            self.assertNotIn("resume", out["error"]["hint"].lower())
            self.assertEqual(out["next_actions"], [])
            self.assertEqual(calls, [])
            self.assertEqual(
                StateStore(state_dir).get_operation("am-res-3")["status"], "unknown",
            )

    def test_blocked_outcome_resume_echoes_saved_result_without_reissue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, common = _interrupted(
                self, tmp, action_argv=["disable"],
                control_exc=RuntimeError("boom"), op_id="am-res-4",
            )
            store = StateStore(state_dir)
            saved = {"schema": SCHEMA_VERSION, "command": "auto-merge", "action": "disable",
                     "ok": False, "exit_code": 1,
                     "error": {"code": "lenovo_only", "message": "Auto-merge control is available on Lenovo only"}}
            store.upsert_operation("am-res-4", {"status": "blocked", "exit_code": 1, "result": saved,
                                                "result_summary": {"ok": False, "exit_code": 1}})
            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("no control call")):
                code, out, _ = _cli(["resume", "--op-id", "am-res-4", *common])
            self.assertEqual(code, 1, out)
            self.assertEqual(out["error"]["code"], "lenovo_only")
            self.assertTrue(out["resumed"])
            self.assertNotIn("reconciled", out)

    def test_completed_outcome_resume_stays_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, common = _interrupted(
                self, tmp, action_argv=["disable"],
                control_exc=RuntimeError("boom"), op_id="am-res-5",
            )
            store = StateStore(state_dir)
            saved = {"schema": SCHEMA_VERSION, "command": "auto-merge", "action": "disable",
                     "ok": True, "exit_code": 0}
            store.upsert_operation("am-res-5", {"status": "completed", "exit_code": 0, "result": saved,
                                                "result_summary": {"ok": True, "exit_code": 0}})
            with mock.patch("t_gitlab.auto_runtime.control", side_effect=AssertionError("no control call")):
                code, out, _ = _cli(["resume", "--op-id", "am-res-5", *common])
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["resumed"])
            self.assertTrue(out["ok"])


class AutoMergeReconcileUnitTests(unittest.TestCase):
    def _record(self, **overrides) -> dict:
        record = {"op_id": "am-u1", "command": "auto-merge", "mode": "lenovo-local",
                  "params": {"action": "disable"}, "status": "unknown", "original_could_run": True}
        record.update(overrides)
        return record

    def test_bridge_mode_records_never_reach_auto_reconcile(self) -> None:
        from t_gitlab import cli_resume

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state")
            store.upsert_operation("am-bridge", {"command": "auto-merge", "mode": "bridge",
                                                 "status": "unknown", "params": {"action": "disable"}})
            args = argparse.Namespace(target=None, reconcile_file=None, reconcile_b64=None)
            calls: list[str] = []

            def record_reconcile(record, *, op_id=None):
                calls.append(str(op_id))
                return {"schema": SCHEMA_VERSION}, EXIT_UNKNOWN_MUTATION

            with mock.patch.object(cli_resume, "bridge_cfg_from_args",
                                   return_value={"queue_dir": str(Path(tmp) / "queue")}), \
                    mock.patch.object(cli_resume, "reconcile_auto_merge", new=record_reconcile):
                with self.assertRaises(Exception) as caught:
                    cli_resume._execute_resume(op_id="am-bridge", args=args, store=store,
                                               active_client=None, client_override=None, mode="lenovo-local")
            self.assertEqual(calls, [], "bridge-mode records must keep the generic resume flow")
            self.assertIn("non-mutating command", str(caught.exception))

    def test_mutating_unknown_payload_shape(self) -> None:
        from t_gitlab.auto_reconcile import reconcile_auto_merge

        payload, code = reconcile_auto_merge(self._record(), op_id="am-u1")
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(payload["error"]["code"], "auto_merge_outcome_unknown")
        self.assertEqual(payload["schema"], SCHEMA_VERSION)
        self.assertEqual(payload["op_id"], "am-u1")
        self.assertEqual(payload["next_actions"], [])

    def test_unknown_action_defaults_to_mutating_unknown(self) -> None:
        from t_gitlab.auto_reconcile import reconcile_auto_merge

        payload, code = reconcile_auto_merge(self._record(params={}))
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(payload["error"]["code"], "auto_merge_outcome_unknown")


if __name__ == "__main__":
    unittest.main()
