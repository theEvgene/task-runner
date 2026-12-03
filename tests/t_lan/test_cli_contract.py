"""Agent-first CLI contract tests: single metadata source, help, UTF-8 safety, and secret-safe logging."""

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
from t_lan.models import redact_secrets  # noqa: E402
from t_lan.spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD  # noqa: E402


class CliContractTest(unittest.TestCase):
    def test_opaque_arguments_and_errors_are_not_logged(self) -> None:
        from t_lan.logging_jsonl import log_event, redact_cli_argv
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log.jsonl"
            argv = ["run", "--argv-json", json.dumps(["curl", "--user", "demo:FIXTURE_ONLY"]), "--unknown", "secret-opaque"]
            log_event(op_id=None, command="run", target=None, status="error", exit_code=2, duration_ms=1,
                      error_reason="demo:FIXTURE_ONLY", args={"argv": argv}, log_path=path)
            logged = path.read_text(encoding="utf-8")
            self.assertNotIn("FIXTURE_ONLY", logged)
            self.assertNotIn("secret-opaque", logged)
            self.assertNotIn("--unknown", logged)
            self.assertNotIn("FIXTURE_ONLY", str(redact_cli_argv(argv)))

    def test_config_error_log_distinguishes_causes_without_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "log.jsonl"
            incomplete = root / "incomplete-config.json"
            incomplete.write_text("{}", encoding="utf-8")
            for cfg in (root / "opaque-private-config.json", incomplete):
                rc, result, _ = helpers.call_cli(
                    ["status", "--job-id", "a" * 32, "--config", str(cfg), "--log-file", str(log)],
                    with_common=False,
                )
                self.assertEqual(rc, 2)
                self.assertEqual(result["error"]["code"], "config_missing")
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                [entry["error_reason"] for entry in entries],
                ["Configuration file not found", "Required queue settings missing"],
            )
            self.assertNotIn("opaque-private-config", json.dumps(entries))

    def test_command_surface_scoped_to_mechanic_1(self) -> None:
        self.assertLessEqual(len(COMMAND_SPECS), MAX_COMMANDS_THRESHOLD)
        names = [c["name"] for c in COMMAND_SPECS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), {"run", "status", "wait", "validate", "workflows", "eval"})
        for excluded in ("pipeline", "diagnose", "recover", "worker-start", "canary", "worker-verify", "targets"):
            self.assertNotIn(excluded, names)

    def test_help_zero_side_effects_and_log_file_precedence(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)
            explicit_log = tmp / "logs" / "explicit.jsonl"
            env_log = tmp / "logs" / "env.jsonl"

            with mock.patch.dict(os.environ, {"T_LAN_LOG_FILE": str(env_log)}):
                rc0, _, raw0 = helpers.call_cli(["--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc0, 0)
                self.assertIn("AGENT WORKFLOW GUIDE:", raw0)
                self.assertIn("workflows", raw0)
                self.assertIn(str(explicit_log), raw0)
                self.assertIn("FromBase64String(", raw0)

                rc_json, help_json, _ = helpers.call_cli(["--help", "--json", "--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc_json, 0)
                self.assertEqual(help_json["log_file"], str(explicit_log))
                self.assertEqual(help_json["command_count"], len(COMMAND_SPECS))

                rc_env, env_json, _ = helpers.call_cli(["--help", "--json"], env=env, with_common=False)
                self.assertEqual(rc_env, 0)
                self.assertEqual(env_json["log_file"], str(env_log))

            for sub in ("run", "status", "wait", "validate", "workflows", "eval"):
                rc_sub, sub_json, _ = helpers.call_cli([sub, "--help", "--json", "--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc_sub, 0)
                self.assertEqual(sub_json["command"]["name"], sub)

            self.assertEqual(list((env["queue"] / "jobs").glob("*.json")), [])
            self.assertFalse(explicit_log.exists())
            self.assertFalse(env_log.exists())

    def test_secret_redaction_including_argv_json_and_command_flags(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_single_queue_env(tmp)
            rc_u, u_out, _ = helpers.call_cli(["no-such-cmd", "--log-file", str(env["log_file"])], env=env, with_common=False)
            self.assertEqual(rc_u, 2)
            self.assertEqual(u_out["error"]["code"], "unknown_command")

            rc_p, p_out, _ = helpers.call_cli(["status", "--op-id", "op-1", "--plan"], env=env)
            self.assertEqual(rc_p, 2)
            self.assertEqual(p_out["error"]["code"], "plan_unsupported")

            rc_cli, cli_out, _ = helpers.call_cli(
                ["run", "--bogus-flag", "--secret", "super-secret-xyz", "--log-file", str(env["log_file"])],
                env=env,
                with_common=False,
            )
            self.assertEqual(rc_cli, 2)
            self.assertEqual(cli_out["error"]["code"], "invalid_cli_args")

            # Shared defect reproduction: --argv-json containing --password sentinel on missing config.
            rc_aj, aj_out, _ = helpers.call_cli(
                [
                    "run",
                    "--plan",
                    "--argv-json",
                    json.dumps(["example", "--password", "DUMMY_REVIEW_VALUE"]),
                    "--config",
                    str(tmp / "absent.json"),
                    "--log-file",
                    str(env["log_file"]),
                ],
                env=env,
                with_common=False,
            )
            self.assertEqual(rc_aj, 2)
            self.assertEqual(aj_out["error"]["code"], "config_missing")

            entries = [json.loads(ln) for ln in env["log_file"].read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(entries), 4)
            self.assertTrue(all(e["schema"] == "t-lan/log/1" and e["error_reason"] for e in entries))
            full_log_text = env["log_file"].read_text(encoding="utf-8")
            self.assertNotIn("super-secret-xyz", full_log_text)
            self.assertNotIn("DUMMY_REVIEW_VALUE", full_log_text)
            self.assertEqual(entries[2]["args"]["argv"], ["run", "--log-file"])

            sample = "Authorization: Bearer secret-tok-999 --password inline-pw password=abc"
            cleaned = redact_secrets(sample)
            self.assertNotIn("secret-tok-999", cleaned)
            self.assertNotIn("inline-pw", cleaned)
            self.assertNotIn("abc", cleaned)

    def test_invalid_utf8_command_file_returns_structured_json_and_logs(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            bad_cmd = tmp / "command.txt"
            bad_cmd.write_bytes(bytes([255]))
            log_path = tmp / "logs" / "utf8-err.jsonl"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(helpers.SCRIPTS_DIR / "t-lan.py"),
                    "validate",
                    "--target-command",
                    "run",
                    "--command-file",
                    str(bad_cmd),
                    "--log-file",
                    str(log_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stderr.strip(), "")
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "command_file_unreadable")
            self.assertTrue(log_path.is_file())
            logged = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(logged["error_code"], "command_file_unreadable")

    def test_docs_workflows_and_agents_index(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            wf_log = Path(tmp_str) / "tlan-wf-test.jsonl"
            rc_wf, wf_out, _ = helpers.call_cli(["workflows", "--log-file", str(wf_log)], with_common=False)
            self.assertEqual(rc_wf, 0)
            self.assertIn("t-jira", wf_out["boundaries"]["jira"])
            self.assertIn("t-gitlab", wf_out["boundaries"]["git_and_gitlab"])
            wf_names = {w["name"] for w in wf_out["workflows"]}
            self.assertEqual(wf_names, {"short_job_roundtrip", "status_and_same_id_wait", "standalone_offline_eval"})
            eval_steps = next(w["steps"] for w in wf_out["workflows"] if w["name"] == "standalone_offline_eval")
            self.assertNotIn("--baseline", eval_steps[0])

            agents_md = (helpers.REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("docs/t-lan.md", agents_md)
            self.assertIn("scripts/t-lan.py", agents_md)
            doc_md = (helpers.REPO_ROOT / "docs" / "t-lan.md").read_text(encoding="utf-8")
            self.assertIn("Practice #1", doc_md)
            self.assertIn("Practice #5", doc_md)
            self.assertIn("scripts/t-lan.py eval --metrics-out", doc_md)


if __name__ == "__main__":
    unittest.main()
