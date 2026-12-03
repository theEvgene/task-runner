"""AC6 CLI contract tests: single metadata source, help, discovery, and secret-safe logging."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402
from t_lan.models import redact_secrets  # noqa: E402
from t_lan.spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD  # noqa: E402


class CliContractTest(unittest.TestCase):
    def test_command_surface_within_threshold(self) -> None:
        self.assertLessEqual(len(COMMAND_SPECS), MAX_COMMANDS_THRESHOLD)
        names = [c["name"] for c in COMMAND_SPECS]
        self.assertEqual(len(names), len(set(names)))
        for required in ("run", "pipeline", "status", "wait", "diagnose", "recover", "worker-start", "canary", "worker-verify", "targets", "validate", "workflows", "eval"):
            self.assertIn(required, names)

    def test_help_zero_side_effects_and_log_file_precedence(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            explicit_log = tmp / "logs" / "explicit.jsonl"
            env_log = tmp / "logs" / "env.jsonl"

            with mock.patch.dict(os.environ, {"T_LAN_LOG_FILE": str(env_log)}):
                rc0, _, raw0 = helpers.call_cli(["--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc0, 0)
                self.assertIn("AGENT WORKFLOW GUIDE:", raw0)
                self.assertIn("--via <secondary>", raw0)
                self.assertIn("scripts/t-lan.py eval", raw0)
                self.assertIn(str(explicit_log), raw0)
                self.assertIn("FromBase64String(", raw0)

                rc_json, help_json, _ = helpers.call_cli(["--help", "--json", "--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc_json, 0)
                self.assertEqual(help_json["log_file"], str(explicit_log))
                self.assertEqual(help_json["command_count"], len(COMMAND_SPECS))

                rc_env, env_json, _ = helpers.call_cli(["--help", "--json"], env=env, with_common=False)
                self.assertEqual(rc_env, 0)
                self.assertEqual(env_json["log_file"], str(env_log))

            for sub in ("run", "recover", "worker-verify", "eval"):
                rc_sub, sub_json, _ = helpers.call_cli([sub, "--help", "--json", "--log-file", str(explicit_log)], env=env, with_common=False)
                self.assertEqual(rc_sub, 0)
                self.assertEqual(sub_json["command"]["name"], sub)

            # Help leaves both queues AND JSONL log files completely untouched.
            for q in env["queues"].values():
                self.assertEqual(list((q / "jobs").glob("*.json")), [])
            self.assertFalse(explicit_log.exists())
            self.assertFalse(env_log.exists())

    def test_unknown_command_parse_error_and_secret_redacted_logging(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = Path(tmp_str)
            env = helpers.make_dual_target_env(tmp)
            rc_u, u_out, _ = helpers.call_cli(["no-such-cmd", "--log-file", str(env["log_file"])], env=env, with_common=False)
            self.assertEqual(rc_u, 2)
            self.assertEqual(u_out["error"]["code"], "unknown_command")

            rc_p, p_out, _ = helpers.call_cli(["status", "--target", "primary", "--op-id", "op-1", "--plan"], env=env)
            self.assertEqual(rc_p, 2)
            self.assertEqual(p_out["error"]["code"], "plan_unsupported")

            # Invalid CLI flag parse error logs redacted argv + error_reason.
            rc_cli, cli_out, _ = helpers.call_cli(
                ["run", "--bogus-flag", "--secret", "super-secret-xyz", "--log-file", str(env["log_file"])],
                env=env,
                with_common=False,
            )
            self.assertEqual(rc_cli, 2)
            self.assertEqual(cli_out["error"]["code"], "invalid_cli_args")

            entries = [json.loads(ln) for ln in env["log_file"].read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(entries), 3)
            self.assertTrue(all(e["schema"] == "t-lan/log/1" and e["error_reason"] for e in entries))
            self.assertNotIn("super-secret-xyz", json.dumps(entries[-1]))
            self.assertEqual(entries[-1]["args"]["argv"], ["run", "--log-file"])

            sample = "Authorization: Bearer secret-tok-999 --key-file C:\\x\\k.key \\\\host\\share password=abc"
            cleaned = redact_secrets(sample)
            self.assertNotIn("secret-tok-999", cleaned)
            self.assertNotIn("abc", cleaned)

    def test_docs_workflows_and_agents_index(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            wf_log = Path(tmp_str) / "tlan-wf-test.jsonl"
            rc_wf, wf_out, _ = helpers.call_cli(["workflows", "--log-file", str(wf_log)], with_common=False)
            self.assertEqual(rc_wf, 0)
            self.assertIn("t-jira", wf_out["boundaries"]["jira"])
            self.assertIn("t-gitlab", wf_out["boundaries"]["git_and_gitlab"])
            self.assertIn("host_bound_authority", wf_out["boundaries"])
            wf_names = {w["name"] for w in wf_out["workflows"]}
            self.assertIn("host_bound_recovery_and_launch_via_secondary", wf_names)
            self.assertIn("standalone_offline_eval", wf_names)

            agents_md = (helpers.REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("docs/t-lan.md", agents_md)
            self.assertIn("scripts/t-lan.py", agents_md)
            doc_md = (helpers.REPO_ROOT / "docs" / "t-lan.md").read_text(encoding="utf-8")
            self.assertIn("Practice #1", doc_md)
            self.assertIn("Practice #5", doc_md)
            self.assertIn("--via <secondary>", doc_md)
            self.assertIn("scripts/t-lan.py eval", doc_md)
            self.assertIn("lenovo-job-reconciliation/2", doc_md)


if __name__ == "__main__":
    unittest.main()
