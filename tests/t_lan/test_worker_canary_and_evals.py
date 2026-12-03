"""AC5 & AC6 tests: host-bound launch outside Job Object, canary resume, and eval regression."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402
from t_lan.evals import finalize_eval_report  # noqa: E402
from t_lan.models import TLanError  # noqa: E402


class WorkerCanaryAndEvalsTest(unittest.TestCase):
    def test_worker_start_distinguishes_launch_from_queue_verified_canary(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            try:
                with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                    rc_p, plan_out, _ = helpers.call_cli(["worker-verify", "--target", "primary", "--plan"], env=env)
                    self.assertEqual(rc_p, 0)
                    self.assertTrue(plan_out["planned"])
                    self.assertFalse(plan_out["process_started"])
                    self.assertFalse(plan_out["queue_verified"])

                    rc_ws, ws_out, _ = helpers.call_cli(["worker-start", "--target", "primary"], env=env)
                    self.assertEqual(rc_ws, 0)
                    self.assertEqual(ws_out["scope"], "worker-launch")
                    self.assertEqual(ws_out["job_outcome"], "not-evaluated")
                    self.assertTrue(ws_out["process_started"])
                    self.assertFalse(ws_out["queue_verified"])
                    self.assertEqual(ws_out["next_actions"][0]["kind"], "canary")

                    rc_can, can_out, _ = helpers.call_cli(["canary", "--target", "primary"], env=env)
                    self.assertEqual(rc_can, 0)
                    self.assertTrue(can_out["queue_verified"])
                    self.assertTrue(can_out["canary_verified"])
                    self.assertTrue(can_out["marker_observed"])
                    self.assertIn("T_LAN_CANARY:primary:", can_out["canary_marker"])

                    rc_wv, wv_out, _ = helpers.call_cli(["worker-verify", "--target", "primary"], env=env)
                    self.assertEqual(rc_wv, 0)
                    self.assertTrue(wv_out["process_started"])
                    self.assertTrue(wv_out["queue_verified"])
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_worker_verify_separates_started_process_from_unverified_queue(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            # Point workerCommand at a sleeper script so launch succeeds (process_started=True)
            # while the queue itself never receives or executes jobs (queue_verified=False).
            sleeper_py = tmp / "fake_idle.py"
            sleeper_py.write_text("import time; time.sleep(30)", encoding="utf-8")
            wcfg = json.loads(env["worker_configs"]["primary"].read_text(encoding="utf-8"))
            wcfg["workerCommand"] = [sys.executable, str(sleeper_py)]
            wcfg["workerMarker"] = "fake_idle.py"
            wcfg["cleanerCommand"] = [sys.executable, str(sleeper_py)]
            wcfg["cleanerMarker"] = "fake_idle.py"
            env["worker_configs"]["primary"].write_text(json.dumps(wcfg), encoding="utf-8")

            try:
                with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                    rc_wv, wv_out, _ = helpers.call_cli(
                        ["worker-verify", "--target", "primary", "--wait", "0.3", "--poll", "0.05"],
                        env=env,
                    )
                self.assertEqual(rc_wv, 3)
                self.assertFalse(wv_out["ok"])
                self.assertTrue(wv_out["process_started"])
                self.assertFalse(wv_out["queue_verified"])
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_canary_resume_same_op_id_reuses_marker_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            p_q = env["queues"]["primary"]
            try:
                # 1. Start canary with worker stopped -> timeout (exit 3), 1 job queued.
                rc_to, _, _ = helpers.call_cli(
                    ["canary", "--target", "primary", "--op-id", "op-can-resume-1", "--wait", "0.2", "--poll", "0.05"],
                    env=env,
                )
                self.assertEqual(rc_to, 3)
                self.assertEqual(len(list((p_q / "jobs").glob("*.json"))), 1)

                # 2. Process the queued canary once, then repeat SAME --op-id -> recovers verified marker cleanly.
                wres = helpers.run_worker_once(p_q, env["key_files"]["primary"], tmp / "shared-primary")
                self.assertEqual(wres.returncode, 0, wres.stderr)

                rc1, c1, _ = helpers.call_cli(["canary", "--target", "primary", "--op-id", "op-can-resume-1"], env=env)
                rc2, c2, _ = helpers.call_cli(["canary", "--target", "primary", "--op-id", "op-can-resume-1"], env=env)
                self.assertEqual(rc1, 0)
                self.assertEqual(rc2, 0)
                self.assertTrue(c1["queue_verified"])
                self.assertTrue(c2["queue_verified"])
                self.assertTrue(c2["canary_verified"])
                self.assertTrue(c2["resumed"])
                self.assertEqual(c1["canary_marker"], c2["canary_marker"])
                self.assertEqual(len(list((p_q / "jobs").glob("*.json"))), 1)
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_host_bound_launch_via_secondary_survives_job_object_termination(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            dell_root = tmp / "dell"
            lenovo_root = tmp / "lenovo"
            dell_env = helpers.make_dual_target_env(dell_root)
            lenovo_env = helpers.make_dual_target_env(lenovo_root)
            trigger_dir = lenovo_root / "host-launcher-triggers"
            trigger_dir.mkdir(parents=True, exist_ok=True)
            allowlist_path = lenovo_root / "launcher-allowlist.json"
            allowlist_path.write_text(json.dumps({"primary": str(lenovo_env["worker_configs"]["primary"])}), encoding="utf-8")
            stop_file = lenovo_root / "launcher.stop"

            # Dell config has a Dell-missing worker_config path and Lenovo-side launcher/queue bindings.
            cfg_data = json.loads(dell_env["cfg_path"].read_text(encoding="utf-8"))
            cfg_data["targets"]["primary"].update(
                {
                    "queue_dir": str(lenovo_env["queues"]["primary"]),
                    "key_file": str(lenovo_env["key_files"]["primary"]),
                    "worker_config": str(dell_root / "non-existent-dell-worker.json"),
                    "worker_state_dir": str(lenovo_root / "wstate-primary"),
                    "lenovo_worker_config": str(lenovo_env["worker_configs"]["primary"]),
                    "lenovo_queue_dir": str(lenovo_env["queues"]["primary"]),
                    "lenovo_key_file": str(lenovo_env["key_files"]["primary"]),
                    "lenovo_worker_state_dir": str(lenovo_root / "wstate-primary"),
                    "host_launcher": {"mode": "local_service", "trigger_dir": str(trigger_dir)},
                }
            )
            cfg_data["targets"]["secondary"].update(
                {
                    "queue_dir": str(lenovo_env["queues"]["secondary"]),
                    "key_file": str(lenovo_env["key_files"]["secondary"]),
                    "lenovo_checkout": str(helpers.REPO_ROOT),
                    "lenovo_worker_config": str(lenovo_env["worker_configs"]["secondary"]),
                    "lenovo_worker_state_dir": str(lenovo_root / "wstate-secondary"),
                }
            )
            dell_env["cfg_path"].write_text(json.dumps(cfg_data), encoding="utf-8")

            # 1. Direct worker-verify on Dell refuses without touching any worker.
            rc_ref, ref_out, _ = helpers.call_cli(["worker-verify", "--target", "primary"], env=dell_env)
            self.assertEqual(rc_ref, 2)
            self.assertEqual(ref_out["error"]["code"], "host_authority_refused")

            # 2. Start healthy secondary worker (with real job_tree Job Object) + out-of-Job-Object serve-launcher.
            launcher_proc: subprocess.Popen[str] | None = None
            try:
                with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                    self.assertEqual(helpers.start_worker_for_test(lenovo_env["worker_configs"]["secondary"]), 0)
                lenovo_env_vars = os.environ.copy()
                lenovo_env_vars["T_LAN_HOST_ROLE"] = "lenovo"
                lenovo_env_vars["T_LAN_PID_AUTHORITY"] = "lenovo"
                host_local_py = helpers.SCRIPTS_DIR / "t_lan" / "host_local.py"
                launcher_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-X",
                        "utf8",
                        str(host_local_py),
                        "serve-launcher",
                        "--trigger-dir",
                        str(trigger_dir),
                        "--allowlist-file",
                        str(allowlist_path),
                        "--stop-file",
                        str(stop_file),
                        "--poll",
                        "0.05",
                    ],
                    env=lenovo_env_vars,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )

                rc_wv, wv_out, _ = helpers.call_cli(
                    ["worker-verify", "--target", "primary", "--via", "secondary"],
                    env=dell_env,
                )
                self.assertEqual(rc_wv, 0, wv_out)
                self.assertTrue(wv_out["relayed"])
                self.assertEqual(wv_out["via_target"], "secondary")
                self.assertTrue(wv_out["process_started"])
                self.assertTrue(wv_out["queue_verified"])
                self.assertTrue(wv_out["launch"]["launcher_outside_job_object"])
                self.assertFalse(wv_out["launch"]["queue_verified"])
                self.assertTrue(wv_out["canary"]["canary_verified"])
                # Relay transport used secondary queue once; signed canary verified strictly on primary queue.
                self.assertEqual(len(list((lenovo_env["queues"]["secondary"] / "jobs").glob("*.json"))), 1)
                self.assertEqual(len(list((lenovo_env["queues"]["primary"] / "jobs").glob("*.json"))), 1)
            finally:
                with contextlib.suppress(OSError):
                    stop_file.write_text("stop", encoding="utf-8")
                if launcher_proc is not None and launcher_proc.poll() is None:
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        launcher_proc.wait(timeout=2)
                    if launcher_proc.poll() is None:
                        launcher_proc.kill()
                helpers.stop_worker_pids(lenovo_env["worker_state_dirs"])

    def test_eval_metrics_persistence_and_baseline_regression(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            metrics_path = tmp / "eval-metrics.jsonl"
            scenarios_ok = [
                {"name": "s1", "passed": True, "cli_calls": 1, "cli_errors": 0, "response_bytes": 100, "expected_calls": 1, "extra_actions": 0, "error_recovery": False},
                {"name": "s2", "passed": True, "cli_calls": 2, "cli_errors": 1, "response_bytes": 200, "expected_calls": 2, "extra_actions": 0, "error_recovery": True},
            ]
            counters = {"total": 3, "ok": 2, "error": 1, "expected": 3}

            ev1, rc1 = finalize_eval_report(scenarios_ok, counters, metrics_out=str(metrics_path))
            self.assertEqual(rc1, 0)
            self.assertTrue(ev1["ok"])
            self.assertEqual(ev1["metrics"]["scenarios_total"], 2)
            self.assertEqual(ev1["metrics"]["pass_rate"], 1.0)
            self.assertTrue(metrics_path.is_file())

            # Passing baseline at 1.0 -> non-regressed exit 0.
            ev2, rc2 = finalize_eval_report(scenarios_ok, counters, baseline_path=str(metrics_path))
            self.assertEqual(rc2, 0)
            self.assertFalse(ev2["baseline_comparison"]["regressed"])
            self.assertEqual(ev2["baseline_comparison"]["delta"], 0.0)

            # Regressed pass_rate below 1.0 -> regressed exit 1.
            scenarios_reg = [scenarios_ok[0], {**scenarios_ok[1], "passed": False}]
            ev3, rc3 = finalize_eval_report(scenarios_reg, counters, baseline_path=str(metrics_path))
            self.assertEqual(rc3, 1)
            self.assertFalse(ev3["ok"])
            self.assertTrue(ev3["baseline_comparison"]["regressed"])
            self.assertEqual(ev3["baseline_comparison"]["delta"], -0.5)

            # Corrupt/missing baseline returns actionable exit 2 via CLI without running eval scenarios.
            log_file = tmp / "eval-cli.jsonl"
            rc_bad, bad_out, _ = helpers.call_cli(
                ["eval", "--baseline", str(tmp / "missing.json"), "--log-file", str(log_file)],
                with_common=False,
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(bad_out["error"]["code"], "eval_baseline_missing")
            # Confirm TLanError also raised directly when baseline missing.
            with self.assertRaises(TLanError):
                finalize_eval_report(scenarios_ok, counters, baseline_path=str(tmp / "missing.json"))


if __name__ == "__main__":
    unittest.main()
