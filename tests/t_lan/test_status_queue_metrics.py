"""Offline subprocess tests for real t-lan status queue metrics integration.

Unlike in-process CLI helpers, these tests start a fresh Python interpreter so
the adapter must locate ``scripts/lan_bridge/queue_metrics.py`` itself rather
than inheriting an already-prepared ``sys.path`` or an injected module.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.t_lan import helpers  # noqa: E402
from t_lan.state import StateStore  # noqa: E402

METRIC_KEYS = (
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
)


def _job_id(n: int) -> str:
    return f"{n:032x}"


class StatusQueueMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = helpers.make_dual_target_env(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _subprocess_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        return env

    def run_status_subprocess(self, target: str, *extra: str) -> tuple[int, dict]:
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            str(helpers.SCRIPTS_DIR / "t-lan.py"),
            "status",
            "--target",
            target,
            *extra,
            "--config",
            str(self.env["cfg_path"]),
            "--state-dir",
            str(self.env["state_dir"]),
            "--log-file",
            str(self.env["log_file"]),
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(self.root),
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        self.assertTrue(proc.stdout.strip(), proc.stderr)
        return proc.returncode, json.loads(proc.stdout)

    def _write_file(self, queue: Path, folder: str, job_id: str, *, age_s: float | None = None) -> Path:
        path = queue / folder / f"{job_id}.json"
        path.write_bytes(b"fixture")
        if age_s is not None:
            stamp = time.time() - age_s
            os.utime(path, (stamp, stamp))
        return path

    def _snapshot_queue(self, queue: Path) -> dict[str, tuple[int, int, bytes]]:
        snap: dict[str, tuple[int, int, bytes]] = {}
        for folder in ("jobs", "results", "claims", "starts"):
            directory = queue / folder
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir()):
                stat = path.stat()
                snap[f"{folder}/{path.name}"] = (stat.st_size, stat.st_mtime_ns, path.read_bytes())
        return snap

    def test_subprocess_status_uses_real_module_metrics_for_concrete_target_queue(self) -> None:
        primary = self.env["queues"]["primary"]
        pending, active, orphan, completed = (_job_id(i) for i in (1, 2, 3, 4))
        self._write_file(primary, "jobs", pending)
        self._write_file(primary, "jobs", active)
        self._write_file(primary, "claims", active, age_s=300.0)
        self._write_file(primary, "claims", orphan, age_s=25.0)
        self._write_file(primary, "jobs", completed)
        self._write_file(primary, "claims", completed, age_s=500.0)
        self._write_file(primary, "results", completed)

        before = self._snapshot_queue(primary)
        started = datetime.now(timezone.utc)
        rc, out = self.run_status_subprocess("primary", "--job-id", _job_id(15))
        finished = datetime.now(timezone.utc)
        after = self._snapshot_queue(primary)

        self.assertEqual(rc, 3)
        self.assertEqual(out["command"], "status")
        self.assertEqual(out["target"], "primary")
        self.assertEqual(out["queue_depth"], 2)
        self.assertEqual(out["pending_count"], 1)
        self.assertEqual(out["active_count"], 1)
        self.assertEqual(out["retained_count"], 1)
        self.assertIsInstance(out["active_job_age_sec"], float)
        self.assertGreaterEqual(out["active_job_age_sec"], 250.0)
        self.assertLess(out["active_job_age_sec"], 400.0)
        measured = datetime.fromisoformat(out["measured_at"])
        self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))
        self.assertGreaterEqual(measured, started)
        self.assertLessEqual(measured, finished)
        for key in METRIC_KEYS:
            self.assertIn(key, out)
        self.assertNotIn("queue_metrics", out)
        self.assertEqual(after, before)

    def test_canonical_plant_retained_claim_with_start_is_retained_not_active(self) -> None:
        primary = self.env["queues"]["primary"]
        jid = helpers.plant_retained_claim(
            primary,
            self.env["keys"]["primary"],
            self.env["workdir"],
            owner_pid=helpers.find_dead_pid(),
            child_pid=helpers.find_dead_pid(),
        )
        claim_path = primary / "claims" / f"{jid}.json"
        self.assertTrue(claim_path.is_file())
        self.assertTrue((primary / "starts" / f"{jid}.json").is_file())
        old = time.time() - 7200.0
        os.utime(claim_path, (old, old))

        before = self._snapshot_queue(primary)
        rc, out = self.run_status_subprocess("primary", "--job-id", _job_id(16))
        after = self._snapshot_queue(primary)

        self.assertEqual(rc, 3)
        self.assertEqual(out["retained_count"], 1)
        self.assertEqual(out["active_count"], 0)
        self.assertIsNone(out["active_job_age_sec"])
        self.assertEqual(out["queue_depth"], 1)
        self.assertEqual(after, before)

    def test_subprocess_status_keeps_primary_and_secondary_queues_independent(self) -> None:
        primary = self.env["queues"]["primary"]
        secondary = self.env["queues"]["secondary"]
        self._write_file(primary, "jobs", _job_id(11))

        self._write_file(secondary, "jobs", _job_id(21))
        self._write_file(secondary, "jobs", _job_id(22))
        self._write_file(secondary, "claims", _job_id(22), age_s=90.0)

        rc_p, primary_out = self.run_status_subprocess("primary", "--job-id", _job_id(30))
        rc_s, secondary_out = self.run_status_subprocess("secondary", "--job-id", _job_id(30))

        self.assertEqual(rc_p, 3)
        self.assertEqual(rc_s, 3)
        self.assertEqual(primary_out["queue_depth"], 1)
        self.assertEqual(primary_out["pending_count"], 1)
        self.assertEqual(primary_out["active_count"], 0)
        self.assertEqual(primary_out["retained_count"], 0)
        self.assertIsNone(primary_out["active_job_age_sec"])
        self.assertEqual(secondary_out["queue_depth"], 2)
        self.assertEqual(secondary_out["pending_count"], 1)
        self.assertEqual(secondary_out["active_count"], 1)
        self.assertEqual(secondary_out["retained_count"], 0)
        self.assertIsInstance(secondary_out["active_job_age_sec"], float)
        self.assertGreaterEqual(secondary_out["active_job_age_sec"], 60.0)

    def test_subprocess_status_reports_unknown_not_empty_when_queue_unavailable(self) -> None:
        shutil.rmtree(self.env["queues"]["primary"])
        StateStore(self.env["state_dir"], target="primary").upsert_operation(
            "op-unavailable", {"status": "in_progress"}
        )
        rc, out = self.run_status_subprocess("primary", "--op-id", "op-unavailable")
        self.assertEqual(rc, 3)
        self.assertEqual(out["command"], "status")
        for key in METRIC_KEYS:
            self.assertIn(key, out)
        for key in ("queue_depth", "active_job_age_sec", "pending_count", "active_count", "retained_count"):
            self.assertIsNone(out[key], (key, out))
        measured = datetime.fromisoformat(out["measured_at"])
        self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))

    def test_adapter_import_without_prior_foundation_setup_uses_real_module(self) -> None:
        queue = self.env["queues"]["primary"]
        self._write_file(queue, "jobs", _job_id(41))
        self._write_file(queue, "claims", _job_id(41), age_s=45.0)
        code = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from t_lan.queue_metrics_view import queue_metrics_fields\n"
            "print(json.dumps(queue_metrics_fields(sys.argv[2])))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code, str(helpers.SCRIPTS_DIR), str(queue)],
            cwd=str(self.root),
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["queue_depth"], 1)
        self.assertEqual(out["pending_count"], 0)
        self.assertEqual(out["active_count"], 1)
        self.assertEqual(out["retained_count"], 0)
        self.assertIsInstance(out["active_job_age_sec"], float)
        self.assertGreaterEqual(out["active_job_age_sec"], 30.0)
        self.assertIsInstance(out["measured_at"], str)


if __name__ == "__main__":
    unittest.main()
