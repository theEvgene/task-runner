"""Portable signed queue test of Dell composition and actual Lenovo CLI arguments.

The fixture reads verified envelopes and invokes the worker CLI in process.
A syntax adapter double uses the existing gate seam, as in submit gate unit
tests. This proves routing/signatures/receipts, not native PowerShell parsing.
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.t_gitlab.gitlab_fakes import run_cli
from tests.t_gitlab.remediation_fakes import RemediationGitLab, inputs
from t_gitlab.bridge_stage import bridge
from t_gitlab.gitlab_client import GitLabClient
from t_gitlab.state import StateStore


class RemediationBridgeTests(unittest.TestCase):
    def test_signed_dell_to_worker_sequence_and_cached_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            argv, common, _, _ = inputs(root, fake)
            queue, shared = root / "queue", root / "shared"
            shared.mkdir()
            key_file = root / "key"
            key_file.write_bytes(b"k" * 32)
            config = root / "bridge.json"
            config.write_text(json.dumps({
                "schema": "task-runner/lan-bridge-config/1", "queue_dir": str(queue),
                "key_file": str(key_file), "lenovo_python": r"C:\Python\python.exe",
                "lenovo_checkout": r"C:\task-runner",
                "shared_dell_dir": str(shared), "shared_lenovo_dir": str(shared),
                "wait_seconds": 1, "poll_seconds": 0.01,
            }))
            commands, op_ids = [], []
            fetch = bridge.fetch_result

            def worker(qdir, key, job_id, **kwargs):
                result_path = Path(qdir) / "results" / f"{job_id}.json"
                if not result_path.exists():
                    job_path = Path(qdir) / "jobs" / f"{job_id}.json"
                    payload = bridge.open_envelope(job_path.read_bytes(), key, "job", job_id)
                    command = payload["command"]
                    self.assertTrue(command.startswith('powershell.exe -NoProfile -NonInteractive -Command "& '))
                    # Decode only shell_command's literal quoted argv, not PowerShell.
                    parts = [part.replace("''", "'") for part in re.findall(r"'((?:[^']|'')*)'", command)]
                    worker_argv = parts[4:]
                    self.assertEqual(worker_argv[1:3], ["--mode", "lenovo-local"])
                    commands.append(worker_argv[0])
                    op_ids.append(worker_argv[worker_argv.index("--op-id") + 1])
                    if worker_argv[0] == "remediation-overview":
                        profile = Path(worker_argv[worker_argv.index("--profile-file") + 1])
                        self.assertIn("t-gitlab-staging", str(profile))
                        self.assertTrue(profile.exists())
                        self.assertIn("--profile-sha256", worker_argv)
                    else:
                        self.assertIn("--require-approval", worker_argv)
                        self.assertIn("--expected-sha", worker_argv)
                    code, receipt = run_cli([*worker_argv, "--state-dir", str(root / "worker-state"),
                                            "--log-file", str(root / "worker-log")], fake)
                    result = bridge.build_result_payload(job_id=job_id, status="completed", exit_code=code,
                                                         stdout=json.dumps(receipt))
                    bridge.publish(str(result_path.parent), job_id, bridge.seal(result, key))
                return fetch(qdir, key, job_id, **kwargs)

            stub = lambda _: bridge._syn.SyntaxVerdict(True, "test-double", "portable wiring test")
            with patch.dict(bridge._syn._ADAPTERS, {"powershell": stub}), patch.object(bridge, "fetch_result", worker), patch.object(
                    GitLabClient, "get", side_effect=AssertionError("Dell must not call GitLab")):
                code, ready = run_cli([*argv, "--config", str(config)])
                self.assertEqual((code, ready["verdict"]), (0, "ready"), ready)
                self.assertEqual(commands, ["remediation-overview", "resolve", "remediation-overview", "job-retry", "remediation-overview"])
                self.assertEqual(len(set(op_ids)), len(op_ids))
                code, replay = run_cli(["resume", "--op-id", "remediation-test", *common])
                self.assertEqual(code, 0, replay)
            self.assertEqual(fake.writes, [("resolve", "thread1"), ("retry", 80)])
            self.assertEqual(len(list((queue / "jobs").glob("*.json"))), 5)
            self.assertEqual(list((shared / "t-gitlab-staging").iterdir()), [])
            for step in ready["steps"]:
                record = StateStore(root / "state").get_operation(step["op_id"])
                self.assertEqual(record["mode"], "bridge")
                self.assertTrue(record["job_id"])

    def test_missing_bridge_config_fails_closed_with_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = RemediationGitLab()
            argv, _, _, _ = inputs(root, fake)
            with patch.object(GitLabClient, "get", side_effect=AssertionError("no local fallback")):
                code, result = run_cli([*argv, "--config", str(root / "absent.json")])
            self.assertEqual(code, 2, result)
            self.assertEqual(result["input"]["blockers"][0]["code"], "bridge_config_missing")
            self.assertEqual(result["steps"], [])


if __name__ == "__main__":
    unittest.main()
