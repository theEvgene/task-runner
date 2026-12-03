"""Operation state location contract across caller working directories."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.t_lan import helpers


class StateLocationTest(unittest.TestCase):
    def test_state_root_keeps_same_operation_across_invoking_directories(self) -> None:
        cli = Path(__file__).resolve().parents[2] / "scripts" / "t-lan.py"
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            env = helpers.make_dual_target_env(root)
            config = json.loads(env["cfg_path"].read_text(encoding="utf-8"))
            callers = [root / "caller-a", root / "caller-b"]
            for caller in callers:
                caller.mkdir()
            command = [
                sys.executable, "-X", "utf8", str(cli), "run",
                "--config", str(env["cfg_path"]), "--log-file", str(env["log_file"]),
                "--op-id", "same-from-both", "--command", "Write-Output ok",
                "--wait", "0.05", "--poll", "0.01",
            ]
            for state in ("relative-state", str(env["state_dir"])):
                config["targets"]["primary"]["state_dir"] = state
                env["cfg_path"].write_text(json.dumps(config), encoding="utf-8")
                observed_ids = []
                for caller in callers:
                    run = subprocess.run(command, cwd=caller, capture_output=True, encoding="utf-8", timeout=15)
                    result = json.loads(run.stdout)
                    expected_exit, code = (
                        (2, "invalid_state_dir") if state == "relative-state" else (3, "bridge_wait_timeout")
                    )
                    self.assertEqual(run.returncode, expected_exit, result)
                    self.assertEqual(result["error"]["code"], code)
                    observed_ids.append(result["error"]["details"].get("job_id"))
                published = list((env["queues"]["primary"] / "jobs").glob("*.json"))
                self.assertEqual(len(published), 0 if state == "relative-state" else 1)
                self.assertEqual(observed_ids[0], observed_ids[1])
