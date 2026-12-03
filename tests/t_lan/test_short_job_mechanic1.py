"""Mechanic 1 tests: prepare/submit, status/wait, same-ID resume, non-replay, tampered MAC refusal, and evals."""

from __future__ import annotations

import base64
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402
from t_lan._foundation import bridge  # noqa: E402
from t_lan.state import StateStore, compute_request_digest  # noqa: E402


class Mechanic1ShortJobTest(unittest.TestCase):
    def test_validate_and_plan_never_mutate_queue(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)
            rc_v, v_out, _ = helpers.call_cli(
                ["validate", "--target-command", "run", "--command", "Write-Output 'ok'"],
                env=env,
            )
            self.assertEqual(rc_v, 0)
            self.assertTrue(v_out["ok"])

            rc_p, p_out, _ = helpers.call_cli(
                ["run", "--command", "Write-Output 'preview'", "--plan"],
                env=env,
            )
            self.assertEqual(rc_p, 0)
            self.assertTrue(p_out["planned"])
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

    def test_relative_queue_or_key_refused_without_publish(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(Path(tmp))
            config = json.loads(env["cfg_path"].read_text(encoding="utf-8"))
            for key, path in (("queue_dir", "queue-default"), ("key_file", "keys/default.key")):
                env["cfg_path"].write_text(json.dumps({**config, key: path}), encoding="utf-8")
                for plan in ([], ["--plan"]):
                    rc, result, _ = helpers.call_cli(
                        ["run", "--command", "Write-Output ok", *plan], env=env
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(result["error"]["code"], "config_invalid")
                    self.assertIn(key, result["error"]["message"])
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

    def test_plan_and_run_refuse_unknown_target_and_invalid_signed_binding(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(
                Path(tmp), target_name="alpha", use_targets_schema=True
            )
            for plan in ([], ["--plan"]):
                for options, code in (
                    (["--target", "beta", "--queue", str(env["queue"]),
                      "--key-file", str(env["key_file"])], "target_not_found"),
                    (["--expected-cwd", "relative"], "bridge_build_failed"),
                ):
                    rc, result, _ = helpers.call_cli(
                        ["run", "--command", "Write-Output ok", *plan, *options], env=env
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(result["error"]["code"], code)
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

    def test_conflicting_command_sources_refused_without_publish(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(Path(tmp))
            for options in (["validate", "--target-command", "run"], ["run", "--plan"], ["run"]):
                for source in (["--command", "echo first"], ["--command-file", "unread-file.ps1"]):
                    rc, result, _ = helpers.call_cli(
                        [*options, *source, "--argv-json", json.dumps(["hostname"])], env=env
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(result["error"]["code"], "mutually_exclusive_options")
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

    def test_explicit_zero_timeout_refused_consistently_without_publish(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(Path(tmp))
            for options in (["validate", "--target-command", "run"], ["run", "--plan"], ["run"]):
                rc, result, _ = helpers.call_cli(
                    [*options, "--command", "Write-Output ok", "--timeout", "0"], env=env
                )
                self.assertEqual(rc, 2, options)
                self.assertEqual(result["error"]["code"], "packed_operation_refused")
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

    def test_named_and_default_queue_roundtrip_same_id_resume_and_max_output_digest(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp, target_name="primary", use_targets_schema=True)
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_config"]), 0)

                argv = [sys.executable, "-X", "utf8", "-c", "print('hello-mechanic-1')"]
                rc1, out1, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-short-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc1, 0)
                self.assertTrue(out1["mac_verified"])
                self.assertEqual(out1["target"], "primary")
                self.assertEqual(out1["lan_job_status"]["schema"], "lan-job-status/1")
                self.assertEqual(out1["lan_job_status"]["outcome"], "finished")
                self.assertIn("hello-mechanic-1", out1["result"]["stdout_preview"])

                jobs_before = len(list((env["queue"] / "jobs").glob("*.json")))
                rc2, out2, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-short-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                jobs_after = len(list((env["queue"] / "jobs").glob("*.json")))
                self.assertEqual(rc2, 0)
                self.assertTrue(out2["resumed"])
                self.assertEqual(out2["job_id"], out1["job_id"])
                self.assertEqual(jobs_before, 1)
                self.assertEqual(jobs_after, 1)

                # A fresh operation cannot adopt another operation's authenticated job.
                rc_bad, _, _ = helpers.call_cli(["status", "--target", "primary", "--op-id", "op-fresh", "--job-id", out1["job_id"]], env=env)
                self.assertEqual(rc_bad, 2)
                changed = [sys.executable, "-c", "print('different')"]
                rc_new, new, _ = helpers.call_cli(["run", "--target", "primary", "--op-id", "op-fresh", "--argv-json", json.dumps(changed)], env=env)
                self.assertEqual(rc_new, 0)
                self.assertNotEqual(new["job_id"], out1["job_id"])
                jobs_after += 1

                # Cached state cannot substitute for the live signed result.
                result_path = env["queue"] / "results" / (out1["job_id"] + ".json")
                signed = result_path.read_bytes()
                result_path.unlink()
                rc_missing, missing, _ = helpers.call_cli(["run", "--target", "primary", "--op-id", "op-short-1", "--argv-json", json.dumps(argv)], env=env)
                self.assertEqual(rc_missing, 3)
                self.assertEqual(missing["error"]["details"]["job_id"], out1["job_id"])
                result_path.write_bytes(signed)

                # Changing max_output with the same --op-id must refuse rather than reuse clipped cached results.
                rc_mo, mo_out, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-short-1", "--max-output", "1024", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc_mo, 2)
                self.assertEqual(mo_out["error"]["code"], "op_id_request_mismatch")

                # Status and wait work by both --op-id and --job-id without resubmitting.
                rc_so, so_out, _ = helpers.call_cli(["status", "--target", "primary", "--op-id", "op-short-1"], env=env)
                self.assertEqual(rc_so, 0)
                self.assertTrue(so_out["mac_verified"])

                rc_sj, sj_out, _ = helpers.call_cli(["status", "--target", "primary", "--job-id", out1["job_id"]], env=env)
                self.assertEqual(rc_sj, 0)
                self.assertTrue(sj_out["mac_verified"])

                rc_wj, wj_out, _ = helpers.call_cli(["wait", "--target", "primary", "--job-id", out1["job_id"]], env=env)
                self.assertEqual(rc_wj, 0)
                self.assertTrue(wj_out["resumed"])
                self.assertEqual(len(list((env["queue"] / "jobs").glob("*.json"))), 2)
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_tampered_mac_refused_by_both_id_forms(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_config"]), 0)
                argv = [sys.executable, "-X", "utf8", "-c", "print('completed-before-tamper')"]
                rc1, out1, _ = helpers.call_cli(
                    ["run", "--op-id", "op-tamper-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc1, 0)
                jid = out1["job_id"]
                helpers.stop_worker_pids(env["worker_state_dirs"])

                rpath = env["queue"] / "results" / f"{jid}.json"
                rdata = json.loads(rpath.read_text(encoding="utf-8"))
                rdata["mac"] = "0" * 64
                rpath.write_text(json.dumps(rdata), encoding="utf-8")

                rc_sj, sj_out, _ = helpers.call_cli(["status", "--job-id", jid], env=env)
                self.assertEqual(rc_sj, 5)
                self.assertFalse(sj_out["ok"])
                self.assertEqual(sj_out["lan_job_status"]["outcome"], "refused")

                rc_so, so_out, _ = helpers.call_cli(["status", "--op-id", "op-tamper-1"], env=env)
                self.assertEqual(rc_so, 5)
                self.assertFalse(so_out["ok"])
                self.assertEqual(so_out["lan_job_status"]["outcome"], "refused")

                rc_ro, ro_out, _ = helpers.call_cli(
                    ["run", "--op-id", "op-tamper-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc_ro, 5)
                self.assertFalse(ro_out["ok"])
                self.assertEqual(ro_out["error"]["code"], "bridge_result_unverifiable")
                self.assertEqual(ro_out["error"]["details"]["lan_job_status"]["outcome"], "refused")

                for ref, value in (("--op-id", "op-tamper-1"), ("--job-id", jid)):
                    rc, result, _ = helpers.call_cli(["wait", ref, value], env=env)
                    self.assertEqual(rc, 5)
                    detail = result.get("error", {}).get("details", result)
                    self.assertEqual(detail["job_id"], jid)
                    self.assertEqual(detail["lan_job_status"]["outcome"], "refused")
                self.assertEqual(len(list((env["queue"] / "jobs").glob("*.json"))), 1)
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_inconclusive_prior_submission_never_replays(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)
            argv = [sys.executable, "-X", "utf8", "-c", "print('never-republish')"]
            _, plan_out, _ = helpers.call_cli(
                ["run", "--op-id", "op-inflight-1", "--plan", "--argv-json", json.dumps(argv)],
                env=env,
            )
            req_digest = compute_request_digest(
                "run",
                "default",
                {
                    "command": plan_out["transport_command"],
                    "dialect": plan_out["dialect"],
                    "cwd": plan_out["working_directory"],
                    "expected_cwd": plan_out["expected_working_directory"],
                    "timeout": plan_out["timeout_seconds"],
                    "max_output": plan_out["max_output_bytes"],
                    "return_files": [],
                    "claims": [],
                },
            )
            store = StateStore(env["state_dir"], target="default")
            store.upsert_operation(
                "op-inflight-1",
                {"status": "submitting", "request_digest": req_digest, "job_id": None},
            )
            with mock.patch.object(bridge, "publish", wraps=bridge.publish) as pub_spy:
                rc, out, _ = helpers.call_cli(
                    ["run", "--op-id", "op-inflight-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
            self.assertEqual(rc, 3)
            self.assertEqual(out["error"]["code"], "op_id_unknown_in_flight")
            self.assertIs(out["error"]["details"]["resubmit_performed"], False)
            self.assertEqual(pub_spy.call_count, 0)
            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])

            # Also verify timeout leaves existing job_id resumable via wait/run without a second publish.
            rc_to, to_out, _ = helpers.call_cli(
                ["run", "--op-id", "op-timeout-1", "--wait", "0.2", "--poll", "0.05", "--argv-json", json.dumps(argv)],
                env=env,
            )
            self.assertEqual(rc_to, 3)
            self.assertEqual(to_out["error"]["code"], "bridge_wait_timeout")
            self.assertEqual(len(list((env["queue"] / "jobs").glob("*.json"))), 1)
            jid = to_out["error"]["details"]["job_id"]
            rc_st, st_out, _ = helpers.call_cli(["status", "--op-id", "op-timeout-1"], env=env)
            self.assertEqual(rc_st, 3)
            self.assertEqual(st_out["job_id"], jid)
            self.assertEqual(st_out["lan_job_status"]["outcome"], "unknown")

    def test_unbound_operation_cannot_wait_on_another_job_or_report_success(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(Path(tmp))
            store = StateStore(env["state_dir"], target="default")
            op_id = "op-unbound"
            job_id = "a" * 32
            record = store.upsert_operation(
                op_id, {"status": "submitting", "job_id": None, "request_digest": "original"}
            )
            with mock.patch("t_lan.bridge_status.bridge_wait.wait_many_windows") as wait:
                wait.return_value = (None, {"status": {"outcome": "unknown"}})
                rc, result, _ = helpers.call_cli(
                    ["wait", "--op-id", op_id, "--job-id", job_id], env=env
                )
            self.assertEqual(rc, 2)
            self.assertEqual(result["error"]["code"], "job_op_mismatch")
            wait.assert_not_called()
            self.assertEqual(store.get_operation(op_id), record)

            store.upsert_operation(op_id, {"status": "completed", "exit_code": 0})
            rc, result, _ = helpers.call_cli(["status", "--op-id", op_id], env=env)
            self.assertEqual(rc, 3)
            self.assertFalse(result["ok"])
            self.assertFalse(result["mac_verified"])
            self.assertIsNone(result["result"])

    def test_job_only_wait_guides_same_job_and_logs_verified_failure_kind(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_single_queue_env(Path(tmp))
            for timed_out, job_id, code in (
                (False, "b" * 32, "worker_failure"),
                (True, "c" * 32, "worker_timeout"),
            ):
                payload = bridge.build_result_payload(
                    job_id, "ok", exit_code=7, timed_out=timed_out,
                    stderr="opaque-worker-output",
                )
                (env["queue"] / "results" / f"{job_id}.json").write_bytes(
                    bridge.seal(payload, env["key"])
                )
                rc, result, _ = helpers.call_cli(["wait", "--job-id", job_id], env=env)
                self.assertEqual(rc, 1)
                self.assertTrue(result["mac_verified"])
                self.assertIsNone(result["op_id"])
                action = shlex.split(result["next_actions"][0]["command"])
                self.assertEqual(action[4:6], ["--job-id", job_id])
                rc, status, _ = helpers.call_cli(action[1:], with_common=False)
                self.assertEqual(rc, 1)
                self.assertTrue(status["mac_verified"])

                log = env["log_file"].read_text(encoding="utf-8")
                events = [json.loads(line) for line in log.splitlines()]
                self.assertEqual([event["error_code"] for event in events[-2:]], [code, code])
                self.assertEqual(events[-1]["error_reason"], code.replace("_", " "))
                self.assertNotIn("opaque-worker-output", log)

    def test_packing_guard_and_domain_boundaries_including_git_branch(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)

            for packed, expected_op in (
                ("Write-Output 'a'; Write-Output 'b'", ";"),
                ("echo a && echo b", "&&"),
                ("echo a || echo b", "||"),
                ("echo a\necho b", "newline-script"),
            ):
                rc, out, _ = helpers.call_cli(["run", "--command", packed], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(out["error"]["code"], "packed_operation_refused")
                self.assertIn(expected_op, out["error"]["details"]["detected_operators"])
                self.assertEqual(out["next_actions"][0]["kind"], "run")

            encoded = base64.b64encode("Write-Output X; Write-Output Y".encode("utf-16-le")).decode("ascii")
            for packed_argv in (
                ["powershell", "-Command", "Write-Output A; Write-Output B"],
                ["pwsh", "-EncodedCommand", encoded],
                ["cmd", "/c", "echo a && echo b"],
            ):
                rc_sa, sa_out, _ = helpers.call_cli(
                    ["run", "--plan", "--argv-json", json.dumps(packed_argv)],
                    env=env,
                )
                self.assertEqual(rc_sa, 2, packed_argv)
                self.assertEqual(sa_out["error"]["code"], "packed_operation_refused")

            for bad_cmd, exp_code in (
                ("glab mr view 15", "boundary_gitlab_delegation"),
                ("git add example.txt", "boundary_git_delegation"),
                ("git branch review-example", "boundary_git_delegation"),
                ("git -C repo add .", "boundary_git_delegation"),
                ("git push origin main", "boundary_git_delegation"),
                ("t-jira read LEL-42", "boundary_jira_delegation"),
            ):
                rc_b, b_out, _ = helpers.call_cli(["run", "--plan", "--command", bad_cmd], env=env)
                self.assertEqual(rc_b, 2, bad_cmd)
                self.assertEqual(b_out["error"]["code"], exp_code)

            # Read-only git branch listing stays permitted in --plan.
            rc_ro, ro_out, _ = helpers.call_cli(["run", "--plan", "--command", "git branch --list"], env=env)
            self.assertEqual(rc_ro, 0)
            self.assertTrue(ro_out["planned"])

    def test_missing_digest_cannot_resume(self) -> None:
        from t_lan.state import operation_matches_request
        self.assertFalse(operation_matches_request({"status": "completed"}, "run", "default", {}))

    def test_synthetic_eval_baseline_comparison(self) -> None:
        from t_lan.evals import finalize_eval_report
        with tempfile.TemporaryDirectory() as tmp:
            metrics = str(Path(tmp) / "metrics.jsonl")
            scenarios = [{"passed": True, "error_recovery": True}]
            counters = {"total": 1, "ok": 1, "error": 0, "expected": 1}
            first, rc = finalize_eval_report(scenarios, counters, metrics_out=metrics)
            self.assertEqual(rc, 0)
            second, rc = finalize_eval_report(scenarios, counters, baseline_path=metrics)
            self.assertEqual(rc, 0)
            self.assertEqual(second["baseline_comparison"]["delta"], 0.0)
            self.assertEqual(first["metrics"]["extra_actions_total"], 0)


if __name__ == "__main__":
    unittest.main()
