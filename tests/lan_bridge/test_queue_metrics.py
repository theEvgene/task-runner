"""Offline contract tests for shared queue-depth metrics (stdlib only).

Fixtures are disposable queue directories under a temp root.  No live queue,
key, network, Lenovo host, lock, recovery or CLI is touched.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "scripts" / "lan_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import queue_metrics as metrics  # noqa: E402

EXPECTED_KEYS = {
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
}


def make_id(n: int) -> str:
    return f"{n:032x}"


class QueueMetricsCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="queue-metrics-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.queue = self.root / "queue"
        for name in ("jobs", "results", "claims"):
            (self.queue / name).mkdir(parents=True)

    def write(self, folder: str, job_id: str, data: bytes = b"envelope") -> Path:
        path = self.queue / folder / f"{job_id}.json"
        path.write_bytes(data)
        return path

    def add_pending(self, job_id: str) -> None:
        self.write("jobs", job_id)

    def add_active(self, job_id: str, *, age_s: float = 0.0) -> Path:
        self.write("jobs", job_id)
        claim = self.write("claims", job_id)
        stamp = time.time() - age_s
        os.utime(claim, (stamp, stamp))
        return claim

    def add_completed(self, job_id: str, *, claim_age_s: float = 0.0) -> None:
        self.write("jobs", job_id)
        claim = self.write("claims", job_id)
        stamp = time.time() - claim_age_s
        os.utime(claim, (stamp, stamp))
        self.write("results", job_id)

    def assert_shape(self, result: dict) -> None:
        self.assertEqual(set(result), EXPECTED_KEYS)
        self.assertIsInstance(result["measured_at"], str)
        measured = datetime.fromisoformat(result["measured_at"])
        self.assertIsNotNone(measured.tzinfo)
        self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))

    def assert_unknown(self, result: dict) -> None:
        self.assert_shape(result)
        for key in EXPECTED_KEYS - {"measured_at"}:
            self.assertIsNone(result[key], (key, result))


class EmptyAndUnavailableTests(QueueMetricsCase):
    def test_empty_queue_reports_zero_counts_and_no_age(self) -> None:
        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(result["queue_depth"], 0)
        self.assertEqual(result["pending_count"], 0)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["retained_count"], 0)
        self.assertIsNone(result["active_job_age_sec"])

    def test_missing_legacy_claims_directory_is_an_empty_claim_set(self) -> None:
        (self.queue / "claims").rmdir()
        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(result["queue_depth"], 0)
        self.assertEqual(result["active_count"], 0)

    def test_unavailable_queues_are_unknown_not_empty(self) -> None:
        missing = self.root / "missing"
        missing_jobs = self.root / "missing-jobs"
        (missing_jobs / "results").mkdir(parents=True)
        missing_results = self.root / "missing-results"
        (missing_results / "jobs").mkdir(parents=True)
        file_root = self.root / "not-a-directory"
        file_root.write_bytes(b"x")
        claims_file = self.root / "claims-file-queue"
        (claims_file / "jobs").mkdir(parents=True)
        (claims_file / "results").mkdir()
        (claims_file / "claims").write_bytes(b"not a directory")
        for bad_root in (missing, missing_jobs, missing_results, file_root, claims_file):
            with self.subTest(root=bad_root):
                self.assert_unknown(metrics.queue_metrics(bad_root))

    def test_unreadable_scan_is_unknown_not_zeroes(self) -> None:
        self.add_active(make_id(1), age_s=5)
        with mock.patch.object(metrics.os, "scandir", side_effect=PermissionError("denied")):
            self.assert_unknown(metrics.queue_metrics(self.queue))


class BusyQueueAndHistoryTests(QueueMetricsCase):
    def test_busy_queue_separates_pending_active_retained_and_completed(self) -> None:
        self.add_pending(make_id(1))
        self.add_pending(make_id(2))
        active_id = make_id(3)
        self.add_active(active_id, age_s=125)
        self.add_completed(make_id(4), claim_age_s=10_000)

        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(result["pending_count"], 2)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["queue_depth"], 3)
        age = result["active_job_age_sec"]
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 124)
        self.assertLess(age, 10_000)

    def test_stale_lease_is_reported_by_age_and_left_untouched(self) -> None:
        job_id = make_id(10)
        claim = self.add_active(job_id, age_s=7_200)
        before = (claim.read_bytes(), claim.stat().st_mtime_ns)
        before_names = sorted(
            str(path.relative_to(self.queue))
            for path in self.queue.rglob("*")
        )

        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["queue_depth"], 1)
        self.assertGreaterEqual(result["active_job_age_sec"], 7_199)
        self.assertEqual((claim.read_bytes(), claim.stat().st_mtime_ns), before)
        self.assertEqual(
            sorted(str(path.relative_to(self.queue))
                   for path in self.queue.rglob("*")),
            before_names,
        )

    def test_retained_claim_without_result_counts_even_without_start(self) -> None:
        self.add_active(make_id(20), age_s=30)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["queue_depth"], 1)

    def test_orphan_claim_is_retained_but_not_an_active_job(self) -> None:
        self.write("claims", make_id(21))
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["queue_depth"], 0)
        self.assertIsNone(result["active_job_age_sec"])

    def test_completed_claim_is_not_retained_or_counted_in_depth(self) -> None:
        self.add_completed(make_id(22), claim_age_s=9_000)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 0)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["retained_count"], 0)
        self.assertEqual(result["queue_depth"], 0)
        self.assertIsNone(result["active_job_age_sec"])

    def test_history_growth_does_not_change_depth_or_scan_results_directory(self) -> None:
        self.add_pending(make_id(30))
        self.add_active(make_id(31), age_s=60)
        baseline = metrics.queue_metrics(self.queue)
        for index in range(100, 260):
            self.add_completed(make_id(index), claim_age_s=50_000)

        scanned: list[str] = []
        original = os.scandir

        def recording_scandir(path):
            scanned.append(os.path.normcase(os.fspath(Path(path))))
            return original(path)

        with mock.patch.object(metrics.os, "scandir", side_effect=recording_scandir):
            result = metrics.queue_metrics(self.queue)

        self.assertEqual(result["pending_count"], baseline["pending_count"])
        self.assertEqual(result["active_count"], baseline["active_count"])
        self.assertEqual(result["retained_count"], baseline["retained_count"])
        self.assertEqual(result["queue_depth"], baseline["queue_depth"])
        self.assertLess(result["active_job_age_sec"], 1_000)
        results_path = os.path.normcase(os.fspath(self.queue / "results"))
        self.assertNotIn(results_path, scanned)
        scanned_names = {Path(path).name for path in scanned}
        self.assertEqual(scanned_names, {"jobs", "claims"})

    def test_non_job_and_temporary_files_are_ignored(self) -> None:
        self.add_pending(make_id(40))
        (self.queue / "jobs" / "not-a-job.json").write_bytes(b"x")
        (self.queue / "jobs" / ("A" * 32 + ".json")).write_bytes(b"x")
        (self.queue / "jobs" / ".tmp.json").write_bytes(b"x")
        (self.queue / "jobs" / f"{make_id(41)}.tmp").write_bytes(b"x")
        (self.queue / "jobs" / f"{make_id(42)}.json").mkdir()
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["queue_depth"], 1)

    def test_future_claim_mtime_clamps_age_to_zero(self) -> None:
        self.add_active(make_id(43))
        claim = self.queue / "claims" / f"{make_id(43)}.json"
        stamp = time.time() + 600
        os.utime(claim, (stamp, stamp))
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["active_job_age_sec"], 0.0)


class QueueIndependenceTests(QueueMetricsCase):
    def test_primary_and_secondary_metrics_are_isolated(self) -> None:
        primary = self.root / "primary"
        secondary = self.root / "secondary"
        for root in (primary, secondary):
            for name in ("jobs", "results", "claims"):
                (root / name).mkdir(parents=True)

        for folder, job_id, data in (
            ("jobs", make_id(50), b"pending"),
            ("jobs", make_id(51), b"active-job"),
            ("claims", make_id(51), b"active-claim"),
        ):
            path = primary / folder / f"{job_id}.json"
            path.write_bytes(data)
            if folder == "claims":
                stamp = time.time() - 900
                os.utime(path, (stamp, stamp))
        (secondary / "jobs" / f"{make_id(60)}.json").write_bytes(b"secondary")

        p1 = metrics.queue_metrics(primary)
        s1 = metrics.queue_metrics(secondary)
        self.assertEqual((p1["pending_count"], p1["active_count"]), (1, 1))
        self.assertEqual((s1["pending_count"], s1["active_count"]), (1, 0))
        self.assertGreaterEqual(p1["active_job_age_sec"], 899)
        self.assertIsNone(s1["active_job_age_sec"])
        self.assertEqual(s1["queue_depth"], 1)

        # Primary becoming unavailable never leaks into secondary or vice versa.
        (primary / "results").rename(primary / "results-away")
        self.assert_unknown(metrics.queue_metrics(primary))
        s2 = metrics.queue_metrics(secondary)
        self.assertEqual(s2["pending_count"], 1)
        self.assertEqual(s2["queue_depth"], 1)
        self.assertIsNone(s2["active_job_age_sec"])


if __name__ == "__main__":
    unittest.main()
