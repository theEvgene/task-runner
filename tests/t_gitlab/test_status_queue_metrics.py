"""AC2 CLI fixture tests: t-gitlab status exposes flattened shared queue metrics."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from bridge_target_fixtures import TargetFixture  # noqa: E402

METRIC_KEYS = (
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
)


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


if __name__ == "__main__":
    unittest.main()
