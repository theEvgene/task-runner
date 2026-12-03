"""AC3 & AC4 tests: dual-queue independence, target constraints, and unknown-first crash recovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402
from t_lan._foundation import bridge, job_reconciliation, worker_proc  # noqa: E402


class MultiQueueAndRecoveryTest(unittest.TestCase):
    def test_unknown_relay_reuses_secondary_job(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            jid = helpers.plant_retained_claim(env["queues"]["primary"], env["keys"]["primary"], env["workdir"], owner_pid=helpers.find_dead_pid(), child_pid=helpers.find_dead_pid())
            args = ["recover", "--target", "primary", "--via", "secondary", "--job-id", jid, "--settle-crash", "--wait", "0.2", "--poll", "0.05"]
            first_rc, first, _ = helpers.call_cli(args, env=env)
            second_rc, second, _ = helpers.call_cli(args, env=env)
            self.assertEqual((first_rc, second_rc), (3, 3))
            self.assertEqual(first["error"]["details"]["job_id"], second["error"]["details"]["job_id"])
            self.assertEqual(len(list((env["queues"]["secondary"] / "jobs").glob("*.json"))), 1)

    def test_stalled_primary_never_blocks_secondary_diagnostics_or_execution(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            dead_jid = helpers.plant_retained_claim(
                env["queues"]["primary"],
                env["keys"]["primary"],
                env["workdir"],
                owner_pid=helpers.find_dead_pid(),
                child_pid=helpers.find_dead_pid(),
            )
            try:
                # From Dell caller, diagnose inspects queues read-only without guessing Lenovo PIDs.
                rc_diag, diag, _ = helpers.call_cli(["diagnose", "--all-targets"], env=env)
                self.assertEqual(rc_diag, 0)
                self.assertTrue(diag["isolation_verified"])
                self.assertIn("secondary", diag["healthy_targets"])
                self.assertIn("primary", diag["degraded_targets"])
                p_diag = next(t for t in diag["targets"] if t["target"] == "primary")
                self.assertFalse(p_diag["pid_observable_locally"])
                self.assertIsNone(p_diag["retained_claims"][0]["owner_alive"])

                # Secondary operates cleanly and proves execution while primary remains stalled.
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["secondary"]), 0)
                rc_can, can, _ = helpers.call_cli(["canary", "--target", "secondary"], env=env)
                self.assertEqual(rc_can, 0)
                self.assertTrue(can["queue_verified"])

                # Primary still holds its stalled job untouched; secondary runs stayed isolated.
                self.assertFalse((env["queues"]["primary"] / "results" / f"{dead_jid}.json").exists())
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_target_isolation_conflict_and_cross_target_refusals(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)

            # Trigger wait-timeout on primary:
            rc_to, to_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--op-id", "op-bound-primary", "--wait", "0.2", "--poll", "0.05", "--command", "Write-Output 'ok'"],
                env=env,
            )
            self.assertEqual(rc_to, 3)
            self.assertEqual(to_out["error"]["code"], "bridge_wait_timeout")
            original_jid = to_out["error"]["details"]["job_id"]

            # Cross-target status/wait/recover with primary's op-id refuses cleanly.
            for cmd in ("status", "wait", "recover"):
                rc_x, x_out, _ = helpers.call_cli([cmd, "--target", "secondary", "--op-id", "op-bound-primary"], env=env)
                self.assertEqual(rc_x, 2)
                self.assertEqual(x_out["error"]["code"], "target_mismatch")

            # Passing primary's worker-config to secondary refuses before launch (on Lenovo authority).
            with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                rc_wc, wc_out, _ = helpers.call_cli(
                    ["worker-start", "--target", "secondary", "--worker-config", str(env["worker_configs"]["primary"]), "--plan"],
                    env=env,
                )
            self.assertEqual(rc_wc, 2)
            self.assertEqual(wc_out["error"]["code"], "target_mismatch")

            # Repeating run with same --op-id re-checks SAME job_id rather than submitting a second job.
            rc_re, re_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--op-id", "op-bound-primary", "--wait", "0.2", "--poll", "0.05", "--command", "Write-Output 'ok'"],
                env=env,
            )
            self.assertEqual(rc_re, 3)
            self.assertEqual(re_out["error"]["details"]["job_id"], original_jid)
            self.assertEqual(len(list((env["queues"]["primary"] / "jobs").glob("*.json"))), 1)

            # Diagnose detects shared_queue_dir and exits 2 (not 0).
            bad_cfg = json.loads(env["cfg_path"].read_text(encoding="utf-8"))
            bad_cfg["targets"]["secondary"]["queue_dir"] = bad_cfg["targets"]["primary"]["queue_dir"]
            bad_cfg_path = tmp / "bad-targets.json"
            bad_cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
            rc_bad, bad_diag, _ = helpers.call_cli(
                ["diagnose", "--all-targets", "--config", str(bad_cfg_path), "--state-dir", str(env["state_dir"]), "--log-file", str(env["log_file"])],
                with_common=False,
            )
            self.assertEqual(rc_bad, 2)
            self.assertFalse(bad_diag["ok"])
            self.assertFalse(bad_diag["isolation_verified"])
            self.assertEqual(bad_diag["isolation_conflicts"][0]["kind"], "shared_queue_dir")
            last_log = json.loads(env["log_file"].read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(last_log["exit_code"], 2)
            self.assertEqual(last_log["error_code"], "isolation_conflict")
            self.assertTrue(last_log["error_reason"])

    def test_op_job_pair_requires_existing_binding(self) -> None:
        from t_lan.state import StateStore
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)
                rc, out, _ = helpers.call_cli(["run", "--target", "primary", "--op-id", "bound", "--argv-json", json.dumps([sys.executable, "-c", "print('ok')"])], env=env)
                self.assertEqual(rc, 0, out)
                jid = out["job_id"]
                StateStore(env["state_dir"], target="primary").upsert_operation("unbound", {"status": "in_progress"})
                for command in ("status", "wait", "recover"):
                    for op in ("never-seen", "unbound"):
                        rc, out, _ = helpers.call_cli([command, "--target", "primary", "--op-id", op, "--job-id", jid], env=env)
                        self.assertEqual(rc, 2, (command, op, out))
                    self.assertEqual(helpers.call_cli([command, "--target", "primary", "--op-id", "bound", "--job-id", jid], env=env)[0], 0)
                    self.assertEqual(helpers.call_cli([command, "--target", "primary", "--job-id", jid], env=env)[0], 0)
                for op in ("never-seen", "unbound"):
                    rc, out, _ = helpers.call_cli(["recover", "--target", "primary", "--via", "secondary", "--op-id", op, "--job-id", jid], env=env)
                    self.assertEqual(rc, 2, out)
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_host_bound_recovery_refuses_dell_and_relays_via_secondary(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            dell_root = tmp / "dell"
            lenovo_root = tmp / "lenovo"
            dell_env = helpers.make_dual_target_env(dell_root)
            lenovo_env = helpers.make_dual_target_env(lenovo_root)

            # Point primary & secondary queues to shared LAN queue paths; keep Lenovo worker_config/state on Lenovo root.
            p_q = lenovo_env["queues"]["primary"]
            p_key = lenovo_env["keys"]["primary"]
            cfg_data = json.loads(dell_env["cfg_path"].read_text(encoding="utf-8"))
            cfg_data["targets"]["primary"].update(
                {
                    "queue_dir": str(p_q),
                    "key_file": str(lenovo_env["key_files"]["primary"]),
                    "worker_config": str(dell_root / "missing-on-dell-primary.json"),
                    "worker_state_dir": str(lenovo_root / "wstate-primary"),
                    "lenovo_worker_config": str(lenovo_env["worker_configs"]["primary"]),
                    "lenovo_queue_dir": str(p_q),
                    "lenovo_key_file": str(lenovo_env["key_files"]["primary"]),
                    "lenovo_worker_state_dir": str(lenovo_root / "wstate-primary"),
                }
            )
            cfg_data["targets"]["secondary"].update(
                {
                    "queue_dir": str(lenovo_env["queues"]["secondary"]),
                    "key_file": str(lenovo_env["key_files"]["secondary"]),
                    "lenovo_checkout": str(helpers.REPO_ROOT),
                    "lenovo_worker_config": str(lenovo_env["worker_configs"]["secondary"]),
                    "lenovo_queue_dir": str(lenovo_env["queues"]["secondary"]),
                    "lenovo_key_file": str(lenovo_env["key_files"]["secondary"]),
                    "lenovo_worker_state_dir": str(lenovo_root / "wstate-secondary"),
                }
            )
            dell_env["cfg_path"].write_text(json.dumps(cfg_data), encoding="utf-8")

            dead_jid = helpers.plant_retained_claim(
                p_q,
                p_key,
                lenovo_env["workdir"],
                owner_pid=helpers.find_dead_pid(),
                child_pid=helpers.find_dead_pid(),
            )
            owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            self.addCleanup(lambda: owner.poll() is None and owner.kill())
            live_jid = helpers.plant_retained_claim(
                p_q,
                p_key,
                lenovo_env["workdir"],
                owner_pid=owner.pid,
                child_pid=helpers.find_dead_pid(),
            )

            # 1. Direct Dell recover (--plan and --settle-crash) must refuse BEFORE any local PID/reconcile calls.
            with (
                mock.patch.object(worker_proc, "is_alive", side_effect=AssertionError("Dell must not probe PIDs")),
                mock.patch.object(job_reconciliation, "reconcile", side_effect=AssertionError("Dell must not reconcile")),
            ):
                rc_dp, dp_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--plan"], env=dell_env)
                rc_ds, ds_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--settle-crash"], env=dell_env)
            self.assertEqual(rc_dp, 2)
            self.assertEqual(dp_out["error"]["code"], "host_authority_refused")
            self.assertEqual(rc_ds, 2)
            self.assertEqual(ds_out["error"]["code"], "host_authority_refused")
            self.assertFalse((p_q / "results" / f"{dead_jid}.json").exists())

            # 2. Start ONLY healthy secondary worker with Lenovo PID authority; primary worker remains stopped.
            try:
                with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                    self.assertEqual(helpers.start_worker_for_test(lenovo_env["worker_configs"]["secondary"]), 0)

                # Secondary rejects relaying to itself or missing --via + --all-targets conflicts.
                rc_self, self_out, _ = helpers.call_cli(["recover", "--target", "secondary", "--via", "secondary", "--job-id", dead_jid, "--plan"], env=dell_env)
                self.assertEqual(rc_self, 2)
                self.assertEqual(self_out["error"]["code"], "via_target_invalid")

                # Relayed diagnose observes Lenovo PIDs through secondary without touching Dell PID table.
                rc_rd, rd_out, _ = helpers.call_cli(["diagnose", "--target", "primary", "--via", "secondary"], env=dell_env)
                self.assertEqual(rc_rd, 0, rd_out)
                self.assertTrue(rd_out["relayed"])
                self.assertEqual(rd_out["via_target"], "secondary")
                p_claims = {c["job_id"]: c for c in rd_out["targets"][0]["retained_claims"]}
                self.assertFalse(p_claims[dead_jid]["owner_alive"])
                self.assertTrue(p_claims[dead_jid]["recoverable"])
                self.assertTrue(p_claims[live_jid]["owner_alive"])

                rc_rl, rl_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", live_jid, "--via", "secondary", "--settle-crash"], env=dell_env)
                self.assertEqual(rc_rl, 3, rl_out)
                self.assertEqual(rl_out["recovery_action"], "refused_owner_active")
                self.assertTrue(rl_out["lock_preserved"])
                relay_result = lenovo_env["queues"]["secondary"] / "results" / f'{rl_out["via_job_id"]}.json'
                signed_result = relay_result.read_bytes()
                relay_result.write_bytes(signed_result[:-5] + b"xxxxx")
                rc_tamper, _, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", live_jid, "--via", "secondary", "--settle-crash"], env=dell_env)
                self.assertNotEqual(rc_tamper, 0)
                self.assertFalse((p_q / "releases" / f"{live_jid}.json").exists())
                relay_result.write_bytes(signed_result)
                owner.terminate()
                owner.wait(timeout=10)
                rc_retry, retry_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", live_jid, "--via", "secondary", "--settle-crash"], env=dell_env)
                self.assertEqual(rc_retry, 0, retry_out)
                self.assertNotEqual(rl_out["via_job_id"], retry_out["via_job_id"])
                self.assertEqual(retry_out["job_id"], live_jid)
                self.assertTrue(retry_out["dell_verified_settlement"])
                bridge.open_envelope((p_q / "releases" / f"{live_jid}.json").read_bytes(), p_key, "release", live_jid)
                bridge.open_envelope((p_q / "results" / f"{live_jid}.json").read_bytes(), p_key, "result", live_jid)

                # Relayed --plan proves crash-settlement eligibility non-destructively.
                rc_rp, rp_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--via", "secondary", "--plan"], env=dell_env)
                self.assertEqual(rc_rp, 0, rp_out)
                self.assertTrue(rp_out["eligible_for_crash_settlement"])
                self.assertFalse((p_q / "results" / f"{dead_jid}.json").exists())

                # Relayed --settle-crash settles primary on Lenovo; Dell MAC-verifies primary result + release.
                rc_rs, rs_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--via", "secondary", "--settle-crash"], env=dell_env)
                self.assertEqual(rc_rs, 0, rs_out)
                self.assertTrue(rs_out["recovery_settled"])
                self.assertTrue(rs_out["dell_verified_settlement"])
                self.assertTrue(rs_out["release_published"])
                self.assertFalse(rs_out["resubmit_performed"])
                # Primary queue never received a relay command job (only the original planted dead & live jobs).
                self.assertEqual(len(list((p_q / "jobs").glob("*.json"))), 2)
                self.assertGreaterEqual(len(list((lenovo_env["queues"]["secondary"] / "jobs").glob("*.json"))), 1)
                verified_res = bridge.open_envelope((p_q / "results" / f"{dead_jid}.json").read_bytes(), p_key, "result", dead_jid)
                self.assertEqual(verified_res["status"], "error")
                self.assertEqual(verified_res["termination"], "unknown")
            finally:
                helpers.stop_worker_pids(lenovo_env["worker_state_dirs"])

    def test_unknown_first_recovery_adopts_result_preserves_live_locks_and_settles_crash(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            p_q = env["queues"]["primary"]
            p_key = env["keys"]["primary"]

            with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                # 1. Unknown timeout while queued -> worker runs once -> recover adopts verified result without replay.
                rc_to, to_out, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-adopt-1", "--wait", "0.2", "--poll", "0.05", "--argv-json", json.dumps([sys.executable, "-X", "utf8", "-c", "print('ADOPTED')"])],
                    env=env,
                )
                self.assertEqual(rc_to, 3)
                orig_jid = to_out["error"]["details"]["job_id"]
                wres = helpers.run_worker_once(p_q, env["key_files"]["primary"], tmp / "shared-primary")
                self.assertEqual(wres.returncode, 0, wres.stderr)
                rc_ad, ad_out, _ = helpers.call_cli(["recover", "--target", "primary", "--op-id", "op-adopt-1"], env=env)
                self.assertEqual(rc_ad, 0)
                self.assertTrue(ad_out["original_checked_first"])
                self.assertEqual(ad_out["recovery_action"], "adopted_verified_result")
                self.assertFalse(ad_out["resubmit_performed"])
                self.assertEqual(ad_out["job_id"], orig_jid)
                self.assertIn("ADOPTED", ad_out["result"]["stdout_preview"])

                # 2. Live owner claim -> refuses recovery and preserves lock.
                live_jid = helpers.plant_retained_claim(p_q, p_key, env["workdir"], owner_pid=os.getpid())
                rc_live, live_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", live_jid, "--settle-crash"], env=env)
                self.assertEqual(rc_live, 3)
                self.assertEqual(live_out["recovery_action"], "refused_owner_active")
                self.assertTrue(live_out["lock_preserved"])
                self.assertFalse((p_q / "releases" / f"{live_jid}.json").exists())

                # 3. Dead owner but active child process tree -> refuses and preserves lock.
                sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
                try:
                    tree_jid = helpers.plant_retained_claim(
                        p_q, p_key, env["workdir"], owner_pid=helpers.find_dead_pid(), child_pid=sleeper.pid
                    )
                    rc_tree, tree_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", tree_jid, "--settle-crash"], env=env)
                    self.assertEqual(rc_tree, 3)
                    self.assertEqual(tree_out["recovery_action"], "refused_child_tree_active")
                    self.assertTrue(tree_out["lock_preserved"])
                finally:
                    sleeper.terminate()
                    sleeper.wait(timeout=5)

                # 4. Dead owner AND dead child tree -> --plan previews, --settle-crash seals non-success + release.
                dead_jid = helpers.plant_retained_claim(
                    p_q, p_key, env["workdir"], owner_pid=helpers.find_dead_pid(), child_pid=helpers.find_dead_pid()
                )
                rc_rp, rp_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--plan"], env=env)
                self.assertEqual(rc_rp, 0)
                self.assertTrue(rp_out["eligible_for_crash_settlement"])
                self.assertFalse((p_q / "results" / f"{dead_jid}.json").exists())

                rc_rs, rs_out, _ = helpers.call_cli(["recover", "--target", "primary", "--job-id", dead_jid, "--settle-crash"], env=env)
                self.assertEqual(rc_rs, 0)
                self.assertTrue(rs_out["recovery_settled"])
                self.assertEqual(rs_out["job_status"], "error")
                self.assertEqual(rs_out["job_terminal_outcome"], "unknown")
                self.assertTrue(rs_out["release_published"])
                self.assertFalse(rs_out["resubmit_performed"])
                verified_res = bridge.open_envelope((p_q / "results" / f"{dead_jid}.json").read_bytes(), p_key, "result", dead_jid)
                self.assertEqual(verified_res["status"], "error")
                self.assertEqual(verified_res["termination"], "unknown")
                self.assertIsNone(verified_res["exit_code"])


if __name__ == "__main__":
    unittest.main()
