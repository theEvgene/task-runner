"""AC2 CLI fixture tests: t-lan status exposes flattened shared queue metrics."""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers  # noqa: E402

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


class StatusQueueMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.env = helpers.make_dual_target_env(self.root)
        self.job_id = "a" * 32

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_status_flattens_metrics_for_concrete_target_queue(self) -> None:
        expected = {
            "queue_depth": 2,
            "active_job_age_sec": 7.5,
            "pending_count": 1,
            "active_count": 1,
            "retained_count": 0,
            "measured_at": "2026-12-20T12:00:00+00:00",
        }
        module, calls = _stub_module(result=expected)
        with mock.patch.dict(sys.modules, {"queue_metrics": module}):
            rc, out, _ = helpers.call_cli(["status", "--target", "primary", "--job-id", self.job_id], env=self.env)
        self.assertEqual(rc, 3)
        self.assertEqual([p.resolve() for p in calls], [Path(self.env["queues"]["primary"]).resolve()])
        for key in METRIC_KEYS:
            self.assertEqual(out[key], expected[key])
        self.assertNotIn("queue_metrics", out)

    def test_metrics_failure_is_unknown_and_never_empty_queue(self) -> None:
        module, calls = _stub_module(error=OSError("queue unavailable"))
        with mock.patch.dict(sys.modules, {"queue_metrics": module}):
            rc, out, _ = helpers.call_cli(["status", "--target", "primary", "--job-id", self.job_id], env=self.env)
        self.assertEqual(rc, 3)
        self.assertEqual(len(calls), 1)
        for key in METRIC_KEYS:
            self.assertIn(key, out)
            self.assertIsNone(out[key])


if __name__ == "__main__":
    unittest.main()
