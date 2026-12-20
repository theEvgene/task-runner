"""AC2 CLI tests: t-gitlab status exposes real shared queue metrics offline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from bridge_target_fixtures import TargetFixture  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "t-gitlab.py"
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


def _stub_module(result=None, error: Exception | None = None):
    calls: list[Path] = []
    module = types.ModuleType("queue_metrics")

    def queue_metrics(queue_root: Path) -> dict:
        calls.append(Path(queue_root))
        if error is not None:
            raise error
        return dict(result or {})

    module.queue_metrics = queue_metrics
    return module, calls


class GitlabStatusQueueMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.fixture = TargetFixture(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _subprocess_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        blocked = {
            "PYTHONPATH", "T_GITLAB_QUEUE", "T_GITLAB_STATE_DIR", "T_GITLAB_LOG_FILE",
            "T_GITLAB_KEY_FILE", "T_LAN_CONFIG",
        }
        env = {key: value for key, value in os.environ.items() if key.upper() not in blocked}
        env["USERPROFILE"] = str(self.root)
        env["HOME"] = str(self.root)
        env.update(extra or {})
        return env

    def _run_status_subprocess(self, *argv: str, env: dict[str, str] | None = None) -> tuple[int, dict]:
        command = [
            sys.executable, "-X", "utf8", str(CLI), "status", *argv,
            "--state-dir", str(self.fixture.state_dir),
            "--log-file", str(self.fixture.log_file),
        ]
        proc = subprocess.run(
            command,
            cwd=str(self.root),
            env=env if env is not None else self._subprocess_env(),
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

    def _queue_snapshot(self, *queues: Path) -> dict[str, tuple[int, int, bytes]]:
        snap: dict[str, tuple[int, int, bytes]] = {}
        for queue in queues:
            for path in sorted(queue.rglob("*")):
                if path.is_file():
                    stat = path.stat()
                    snap[str(path.relative_to(self.root))] = (
                        stat.st_size, stat.st_mtime_ns, path.read_bytes()
                    )
        return snap

    def test_named_status_flattens_metrics_for_selected_queue(self) -> None:
        f, op_id = self.fixture, "op-status-metrics"
        self.assertEqual(f.submit(op_id)[0], 3)
        expected = {
            "queue_depth": 1,
            "active_job_age_sec": 12.25,
            "pending_count": 0,
            "active_count": 1,
            "retained_count": 0,
            "measured_at": "2026-12-20T12:34:56+00:00",
        }
        module, calls = _stub_module(result=expected)
        with mock.patch.dict(sys.modules, {"queue_metrics": module}):
            code, status = f.cli("status", "--op-id", op_id, *f.named_args("secondary"))
        self.assertEqual(code, 3)
        self.assertEqual([p.resolve() for p in calls], [f.queues["secondary"].resolve()])
        for key in METRIC_KEYS:
            self.assertEqual(status[key], expected[key])
        self.assertNotIn("queue_metrics", status)

    def test_legacy_status_uses_explicit_queue_and_survives_metrics_failure(self) -> None:
        f, op_id = self.fixture, "legacy-status-metrics"
        f.store.upsert_operation(
            op_id,
            {
                "command": "approve",
                "mode": "bridge",
                "status": "completed",
                "job_id": "b" * 32,
                "result": {"schema": "t-gitlab/1", "ok": True, "command": "approve"},
            },
        )
        module, calls = _stub_module(error=OSError("queue unavailable"))
        with mock.patch.dict(sys.modules, {"queue_metrics": module}):
            code, status = f.cli("status", "--op-id", op_id, "--queue", str(f.queues["primary"]))
        self.assertEqual(code, 0)
        self.assertEqual([p.resolve() for p in calls], [f.queues["primary"].resolve()])
        for key in METRIC_KEYS:
            self.assertIn(key, status)
            self.assertIsNone(status[key])

    def test_status_without_concrete_queue_reports_unknown_without_calling_metrics(self) -> None:
        f, op_id = self.fixture, "no-queue-metrics"
        f.store.upsert_operation(
            op_id,
            {
                "command": "approve",
                "mode": "bridge",
                "status": "completed",
                "job_id": "c" * 32,
                "result": {"schema": "t-gitlab/1", "ok": True, "command": "approve"},
            },
        )
        missing_cfg = self.root / "absent-lan-bridge.json"
        module, calls = _stub_module(result={"queue_depth": 0, "pending_count": 0})
        env = {"USERPROFILE": str(self.root), "HOME": str(self.root), "T_GITLAB_QUEUE": ""}
        with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"queue_metrics": module}):
            code, status = f.cli("status", "--op-id", op_id, "--config", str(missing_cfg))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        for key in METRIC_KEYS:
            self.assertIsNone(status[key])

    def test_subprocess_named_status_uses_saved_route_and_real_metrics_read_only(self) -> None:
        f, op_id = self.fixture, "subprocess-named-status"
        self.assertEqual(f.submit(op_id, target="secondary")[0], 3)
        f.complete(op_id, target="secondary")
        # The saved route, not the config file or environment, selects the queue.
        f.config_path.unlink()

        secondary, primary = f.queues["secondary"], f.queues["primary"]
        pending, active, orphan, completed, stale = (_job_id(i) for i in (1, 2, 3, 4, 5))
        self._write_file(secondary, "jobs", pending)
        self._write_file(secondary, "jobs", active)
        self._write_file(secondary, "claims", active, age_s=150.0)
        self._write_file(secondary, "claims", orphan, age_s=20.0)
        self._write_file(secondary, "jobs", stale)
        self._write_file(secondary, "claims", stale, age_s=7_200.0)
        self._write_file(secondary, "jobs", completed)
        self._write_file(secondary, "claims", completed, age_s=9_000.0)
        self._write_file(secondary, "results", completed)
        # Decoy work in the other queue must not leak into the selected route.
        self._write_file(primary, "jobs", _job_id(11))
        self._write_file(primary, "jobs", _job_id(12))

        before = self._queue_snapshot(primary, secondary)
        state_before = f.store.path.read_bytes()
        env = self._subprocess_env({"T_GITLAB_QUEUE": str(primary)})
        rc, out = self._run_status_subprocess("--op-id", op_id, env=env)
        after = self._queue_snapshot(primary, secondary)

        self.assertEqual(rc, 3)
        self.assertEqual(out["command"], "status")
        self.assertEqual(out["target"], "secondary")
        # Depth includes the unfinished stale job but excludes the orphan claim.
        self.assertEqual(out["queue_depth"], 3)
        self.assertEqual(out["pending_count"], 1)
        self.assertEqual(out["active_count"], 1)
        # Orphan and stale job-bound claims are retained separately from active
        # ownership; the fresh active claim must never be added to retained_count.
        self.assertEqual(out["retained_count"], 2)
        self.assertIsInstance(out["active_job_age_sec"], float)
        self.assertGreaterEqual(out["active_job_age_sec"], 120.0)
        self.assertLess(out["active_job_age_sec"], 1_000.0)
        measured = datetime.fromisoformat(out["measured_at"])
        self.assertIsNotNone(measured.tzinfo)
        self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))
        for key in METRIC_KEYS:
            self.assertIn(key, out)
        self.assertNotIn("queue_metrics", out)
        self.assertEqual(after, before)
        self.assertEqual(f.store.path.read_bytes(), state_before)

    def test_subprocess_legacy_status_prefers_explicit_queue_over_environment(self) -> None:
        f, op_id = self.fixture, "subprocess-legacy-queue"
        f.store.upsert_operation(
            op_id,
            {
                "command": "approve",
                "mode": "bridge",
                "status": "completed",
                "job_id": "b" * 32,
                "result": {"schema": "t-gitlab/1", "ok": True, "command": "approve"},
            },
        )
        primary, secondary = f.queues["primary"], f.queues["secondary"]
        pending, active = _job_id(21), _job_id(22)
        self._write_file(primary, "jobs", pending)
        self._write_file(primary, "jobs", active)
        self._write_file(primary, "claims", active, age_s=60.0)
        self._write_file(secondary, "jobs", _job_id(31))

        before = self._queue_snapshot(primary, secondary)
        env = self._subprocess_env({"T_GITLAB_QUEUE": str(secondary)})
        rc, out = self._run_status_subprocess("--op-id", op_id, "--queue", str(primary), env=env)
        after = self._queue_snapshot(primary, secondary)

        self.assertEqual(rc, 0)
        self.assertEqual(out["queue_depth"], 2)
        self.assertEqual(out["pending_count"], 1)
        self.assertEqual(out["active_count"], 1)
        self.assertIsInstance(out["active_job_age_sec"], float)
        self.assertGreaterEqual(out["active_job_age_sec"], 45.0)
        self.assertIsNotNone(datetime.fromisoformat(out["measured_at"]).tzinfo)
        self.assertEqual(after, before)

    def test_subprocess_legacy_config_route_and_unavailable_queue_unknown(self) -> None:
        f, op_id = self.fixture, "subprocess-legacy-config"
        f.store.upsert_operation(
            op_id,
            {
                "command": "approve",
                "mode": "bridge",
                "status": "completed",
                "job_id": "c" * 32,
                "result": {"schema": "t-gitlab/1", "ok": True, "command": "approve"},
            },
        )
        primary, secondary = f.queues["primary"], f.queues["secondary"]
        self._write_file(secondary, "jobs", _job_id(41))
        self._write_file(primary, "jobs", _job_id(51))
        legacy_cfg = self.root / "legacy-lan-bridge.json"
        legacy_cfg.write_text(
            json.dumps({"schema": "task-runner/lan-bridge-config/1", "queue_dir": str(secondary)}),
            encoding="utf-8",
        )
        env = self._subprocess_env({"T_GITLAB_QUEUE": str(primary)})

        rc, out = self._run_status_subprocess(
            "--op-id", op_id, "--config", str(legacy_cfg), env=env
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["queue_depth"], 1)
        self.assertEqual(out["pending_count"], 1)
        self.assertEqual(out["active_count"], 0)
        self.assertIsNone(out["active_job_age_sec"])

        missing = self.root / "unavailable-queue"
        rc, unknown = self._run_status_subprocess(
            "--op-id", op_id, "--config", str(legacy_cfg), "--queue", str(missing), env=env
        )
        self.assertEqual(rc, 0)
        for key in ("queue_depth", "active_job_age_sec", "pending_count", "active_count", "retained_count"):
            self.assertIsNone(unknown[key])
        self.assertIsInstance(unknown["measured_at"], str)
        self.assertIsNotNone(datetime.fromisoformat(unknown["measured_at"]).tzinfo)


if __name__ == "__main__":
    unittest.main()
