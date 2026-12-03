"""AC1 & AC2 tests: short signed jobs, split guidance, boundaries, and pipelines."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402
from t_lan._foundation import bridge  # noqa: E402
from t_lan.state import StateStore  # noqa: E402


class ShortJobsAndSplitTest(unittest.TestCase):
    def test_validate_and_plan_never_mutate_queue(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            rc_v, v_out, _ = helpers.call_cli(
                ["validate", "--target-command", "run", "--target", "primary", "--command", "Write-Output 'ok'"],
                env=env,
            )
            self.assertEqual(rc_v, 0)
            self.assertTrue(v_out["ok"])

            rc_p, p_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--command", "Write-Output 'preview'", "--plan"],
                env=env,
            )
            self.assertEqual(rc_p, 0)
            self.assertTrue(p_out["planned"])
            self.assertEqual(list((env["queues"]["primary"] / "jobs").glob("*.json")), [])

    def test_short_job_roundtrip_and_op_id_idempotency(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)

                argv = [sys.executable, "-X", "utf8", "-c", "print('hello-lan')"]
                rc1, out1, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-short-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc1, 0)
                self.assertTrue(out1["mac_verified"])
                self.assertEqual(out1["lan_job_status"]["schema"], "lan-job-status/1")
                self.assertEqual(out1["lan_job_status"]["outcome"], "finished")
                self.assertIn("hello-lan", out1["result"]["stdout_preview"])

                jobs_before = len(list((env["queues"]["primary"] / "jobs").glob("*.json")))
                rc2, out2, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-short-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                jobs_after = len(list((env["queues"]["primary"] / "jobs").glob("*.json")))
                self.assertEqual(rc2, 0)
                self.assertTrue(out2["resumed"])
                self.assertEqual(jobs_before, 1)
                self.assertEqual(jobs_after, 1)
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_packed_command_refused_with_split_guidance_and_boundaries(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)

            for packed, expected_op in (
                ("Write-Output 'a'; Write-Output 'b'", ";"),
                ("echo a && echo b", "&&"),
                ("echo a || echo b", "||"),
                ("echo a\necho b", "newline-script"),
            ):
                rc, out, _ = helpers.call_cli(["run", "--target", "primary", "--command", packed], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(out["error"]["code"], "packed_operation_refused")
                self.assertIn(expected_op, out["error"]["details"]["detected_operators"])
                self.assertGreaterEqual(len(out["error"]["details"]["proposed_steps"]), 2)
                self.assertEqual(out["next_actions"][0]["kind"], "pipeline")

            # Nested shell argv packing must also be refused, even in --plan mode.
            encoded = base64.b64encode("Write-Output X; Write-Output Y".encode("utf-16-le")).decode("ascii")
            for packed_argv in (
                ["powershell", "-Command", "Write-Output A; Write-Output B"],
                ["pwsh", "-EncodedCommand", encoded],
                ["cmd", "/c", "echo a && echo b"],
            ):
                rc_sa, sa_out, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--plan", "--argv-json", json.dumps(packed_argv)],
                    env=env,
                )
                self.assertEqual(rc_sa, 2, packed_argv)
                self.assertEqual(sa_out["error"]["code"], "packed_operation_refused")

            # Non-shell python -c with single expression still succeeds in --plan.
            rc_py, py_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--plan", "--argv-json", json.dumps([sys.executable, "-X", "utf8", "-c", "print('ok')"])],
                env=env,
            )
            self.assertEqual(rc_py, 0)
            self.assertTrue(py_out["planned"])

            rc_to, to_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--command", "Write-Output 'x'", "--timeout", "900"],
                env=env,
            )
            self.assertEqual(rc_to, 2)
            self.assertEqual(to_out["error"]["code"], "packed_operation_refused")

            for bad_cmd, exp_code in (
                ("glab mr view 15", "boundary_gitlab_delegation"),
                ("git add example.txt", "boundary_git_delegation"),
                ("git branch review-example", "boundary_git_delegation"),
                ("git -C repo add .", "boundary_git_delegation"),
                ("git push origin main", "boundary_git_delegation"),
                ("t-jira read LEL-42", "boundary_jira_delegation"),
            ):
                rc_b, b_out, _ = helpers.call_cli(["run", "--target", "primary", "--plan", "--command", bad_cmd], env=env)
                self.assertEqual(rc_b, 2, bad_cmd)
                self.assertEqual(b_out["error"]["code"], exp_code)

    def test_pipeline_verifies_each_step_and_stops_on_failure_and_unknown(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)
                steps = [
                    {"id": "step-a", "argv": [sys.executable, "-X", "utf8", "-c", "print('CALLER_OWNED_OK')"]},
                    {"id": "step-b", "depends_on": ["step-a"], "argv": [sys.executable, "-X", "utf8", "-c", "import sys; sys.exit(2)"]},
                    {"id": "step-c", "depends_on": ["step-b"], "argv": [sys.executable, "-X", "utf8", "-c", "print('NEVER')"]},
                ]
                rc_f, f_out, _ = helpers.call_cli(
                    ["pipeline", "--target", "primary", "--op-id", "op-pipe-fail", "--steps-json", json.dumps(steps)],
                    env=env,
                )
                self.assertEqual(rc_f, 1)
                self.assertTrue(f_out["publication_contents_caller_owned"])
                self.assertEqual(f_out["stopped_at_step"], "step-b")
                self.assertEqual(f_out["steps"][0]["status"], "completed")
                self.assertEqual(f_out["steps"][1]["status"], "failed")
                self.assertEqual(f_out["steps"][2]["status"], "skipped_dependency_halted")
                self.assertIsNone(f_out["steps"][2]["job_id"])
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

            # Now test halt on unknown timeout (no worker running on secondary, short wait).
            rc_unk, unk_out, _ = helpers.call_cli(
                [
                    "pipeline",
                    "--target",
                    "secondary",
                    "--wait",
                    "0.25",
                    "--poll",
                    "0.05",
                    "--steps-json",
                    json.dumps(
                        [
                            {"id": "s1", "command": "Write-Output 's1'"},
                            {"id": "s2", "depends_on": ["s1"], "command": "Write-Output 's2'"},
                        ]
                    ),
                ],
                env=env,
            )
            self.assertEqual(rc_unk, 3)
            self.assertEqual(unk_out["stopped_at_step"], "s1")
            self.assertEqual(unk_out["steps"][0]["status"], "unknown")
            self.assertEqual(unk_out["steps"][1]["status"], "skipped_dependency_halted")
            self.assertEqual(unk_out["next_actions"][0]["kind"], "recover")

    def test_tampered_result_overrides_cached_success_across_job_and_op_id(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)
                argv = [sys.executable, "-X", "utf8", "-c", "print('completed-before-tamper')"]
                rc1, out1, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-tamper-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc1, 0)
                jid = out1["job_id"]
                helpers.stop_worker_pids(env["worker_state_dirs"])

                # Corrupt MAC on the stored result envelope after completion.
                rpath = env["queues"]["primary"] / "results" / f"{jid}.json"
                rdata = json.loads(rpath.read_text(encoding="utf-8"))
                rdata["mac"] = "0" * 64
                rpath.write_text(json.dumps(rdata), encoding="utf-8")

                rc_sj, sj_out, _ = helpers.call_cli(["status", "--target", "primary", "--job-id", jid], env=env)
                self.assertEqual(rc_sj, 5)
                self.assertEqual(sj_out["lan_job_status"]["outcome"], "refused")

                rc_so, so_out, _ = helpers.call_cli(["status", "--target", "primary", "--op-id", "op-tamper-1"], env=env)
                self.assertEqual(rc_so, 5)
                self.assertEqual(so_out["lan_job_status"]["outcome"], "refused")

                rc_ro, ro_out, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-tamper-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
                self.assertEqual(rc_ro, 5)
                self.assertFalse(ro_out["ok"])
                self.assertEqual(ro_out["error"]["code"], "bridge_result_unverifiable")
                self.assertEqual(ro_out["error"]["details"]["lan_job_status"]["outcome"], "refused")
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_pipeline_resume_rechecks_signed_result(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)
                steps = [{"id": "one", "argv": [sys.executable, "-c", "print('ok')"]},
                         {"id": "two", "depends_on": ["one"], "argv": [sys.executable, "-c", "print('ok')"]}]
                args = ["pipeline", "--target", "primary", "--op-id", "pipe-tamper", "--steps-json", json.dumps(steps)]
                rc, out, _ = helpers.call_cli(args, env=env)
                self.assertEqual(rc, 0, out)
                jid = out["steps"][0]["job_id"]
                path = env["queues"]["primary"] / "results" / f"{jid}.json"
                envelope = json.loads(path.read_text())
                envelope["mac"] = "0" * 64
                path.write_text(json.dumps(envelope))
                jobs = list((env["queues"]["primary"] / "jobs").glob("*.json"))
                self.assertEqual(helpers.call_cli(["status", "--target", "primary", "--job-id", jid], env=env)[0], 5)
                rc, out, _ = helpers.call_cli(args, env=env)
                self.assertEqual(rc, 5, out)
                self.assertEqual(out["steps"][0]["job_id"], jid)
                self.assertEqual(out["steps"][1]["status"], "skipped_dependency_halted")
                self.assertEqual(jobs, list((env["queues"]["primary"] / "jobs").glob("*.json")))
                path.unlink()
                rc, out, _ = helpers.call_cli(args + ["--wait", "0.2", "--poll", "0.05"], env=env)
                self.assertNotEqual(rc, 0, out)
                self.assertEqual(out["steps"][1]["status"], "skipped_dependency_halted")
                self.assertEqual(jobs, list((env["queues"]["primary"] / "jobs").glob("*.json")))
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])

    def test_read_only_git_branch_forms(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            for command in ("git branch", "git branch --list review-*", "git branch --show-current", "git branch --color --list review-*", "git status", "git config --local review.example", "git config --local --get review.example"):
                rc, out, _ = helpers.call_cli(["run", "--target", "primary", "--plan", "--command", command], env=env)
                self.assertEqual(rc, 0, (command, out))

    def test_git_config_write_is_refused_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            for command in ("git config --local review.example value", "git config --local --unset review.example"):
                rc, out, _ = helpers.call_cli(["run", "--target", "primary", "--plan", "--command", command], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(out["error"]["code"], "boundary_git_delegation")

    def test_pipeline_refuses_git_writes_and_unknown_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            for command in (
                "git remote set-head origin --auto", "git remote set-branches origin main",
                "git remote update origin", "git sparse-checkout set src",
                "git custom-alias", "git diff --output patch.diff",
                "git branch --color review-proof", "git branch --column review-proof",
                "git branch --abbrev review-proof",
            ):
                steps = [{"id": "git-step", "command": command}]
                rc, result, _ = helpers.call_cli(
                    ["pipeline", "--target", "primary", "--plan", "--steps-json", json.dumps(steps)],
                    env=env,
                )
                self.assertEqual(rc, 2, result)
                self.assertEqual(result["error"]["code"], "boundary_git_delegation")
            self.assertEqual(list((env["queues"]["primary"] / "jobs").glob("*.json")), [])

    def test_interrupted_submitting_op_refuses_blind_resubmit_even_with_empty_queue(self) -> None:
        from t_lan.state import compute_request_digest  # noqa: E402

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            argv = [sys.executable, "-X", "utf8", "-c", "print('never-republish')"]
            _, plan_out, _ = helpers.call_cli(
                ["run", "--target", "primary", "--op-id", "op-inflight-1", "--plan", "--argv-json", json.dumps(argv)],
                env=env,
            )
            req_digest = compute_request_digest(
                "run",
                "primary",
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
            store = StateStore(env["state_dir"], target="primary")
            store.upsert_operation(
                "op-inflight-1",
                {
                    "status": "submitting",
                    "request_digest": req_digest,
                    "job_id": None,
                },
            )
            with mock.patch.object(bridge, "publish", wraps=bridge.publish) as pub_spy:
                rc, out, _ = helpers.call_cli(
                    ["run", "--target", "primary", "--op-id", "op-inflight-1", "--argv-json", json.dumps(argv)],
                    env=env,
                )
            self.assertEqual(rc, 3)
            self.assertEqual(out["error"]["code"], "op_id_unknown_in_flight")
            self.assertIs(out["resubmit_performed"], False)
            self.assertEqual(pub_spy.call_count, 0)
            self.assertEqual(list((env["queues"]["primary"] / "jobs").glob("*.json")), [])

    def test_pipeline_manifest_identity_and_type_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)

            # Invalid manifest field types must return structured JSON exit 2 (never uncaught TypeError).
            for bad_step, expected_code in (
                ({"id": "s1", "command": "Write-Output 1", "claims": 123}, "steps_malformed"),
                ({"id": "s1", "command": "Write-Output 1", "return_files": "not-a-list"}, "steps_malformed"),
                ({"id": "s1", "command": "Write-Output 1", "depends_on": 99}, "invalid_step_dependency"),
                ({"id": "s1", "command": "Write-Output 1", "timeout": True}, "packed_operation_refused"),
            ):
                rc_bad, bad_out, _ = helpers.call_cli(
                    ["pipeline", "--target", "primary", "--plan", "--steps-json", json.dumps([bad_step])],
                    env=env,
                )
                self.assertEqual(rc_bad, 2, bad_step)
                self.assertEqual(bad_out["error"]["code"], expected_code)

            # Mutating claims/return_files after step completion with same --op-id must refuse as mismatch.
            try:
                self.assertEqual(helpers.start_worker_for_test(env["worker_configs"]["primary"]), 0)
                claim_a = f"file:{env['workdir'] / 'a.txt'}"
                claim_b = f"file:{env['workdir'] / 'b.txt'}"
                step_orig = [{"id": "s1", "argv": [sys.executable, "-X", "utf8", "-c", "print('ok')"], "claims": [claim_a], "return_files": []}]
                rc_ok, ok_out, _ = helpers.call_cli(
                    ["pipeline", "--target", "primary", "--op-id", "op-manifest-1", "--steps-json", json.dumps(step_orig)],
                    env=env,
                )
                self.assertEqual(rc_ok, 0, ok_out)
                self.assertTrue(ok_out["ok"])

                step_mutated = [{"id": "s1", "argv": [sys.executable, "-X", "utf8", "-c", "print('ok')"], "claims": [claim_b], "return_files": ["out.txt"]}]
                rc_mut, mut_out, _ = helpers.call_cli(
                    ["pipeline", "--target", "primary", "--op-id", "op-manifest-1", "--steps-json", json.dumps(step_mutated)],
                    env=env,
                )
                self.assertEqual(rc_mut, 2)
                self.assertEqual(mut_out["error"]["code"], "op_id_request_mismatch")
            finally:
                helpers.stop_worker_pids(env["worker_state_dirs"])


if __name__ == "__main__":
    unittest.main()
