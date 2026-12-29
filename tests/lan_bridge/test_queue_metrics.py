"""Offline contract tests for shared queue-depth metrics (stdlib only).

Disposable canonical queue fixtures with ephemeral keys under a temp root;
no live queue, key, network, Lenovo host, lock, recovery or CLI is touched.
"""

from __future__ import annotations

import hashlib
import os
import secrets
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

import lan_bridge as bridge  # noqa: E402
import queue_metrics as metrics  # noqa: E402

EXPECTED_KEYS = {
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
}
COUNT_KEYS = ("queue_depth", "pending_count", "active_count", "retained_count")
WORKDIR = r"C:\task-runner-fixture"


class QueueMetricsCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="queue-metrics-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = os.urandom(32)
        self.owner = {"instance": secrets.token_hex(16), "pid": 4242}
        self.queue = self.new_queue()

    def new_queue(self, name: str = "queue") -> Path:
        root = self.root / name
        root.mkdir(parents=True, exist_ok=True)
        for folder in ("jobs", "results", "claims", "starts", "releases",
                       "reservations"):
            (root / folder).mkdir(exist_ok=True)
        return root

    def new_id(self) -> str:
        return secrets.token_hex(16)

    @staticmethod
    def iso(epoch: float) -> str:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(
            timespec="seconds")

    def add_job(self, job_id: str, *, q: Path | None = None) -> str:
        q = self.queue if q is None else q
        payload = bridge.build_job_payload(
            job_id=job_id, command="Write-Output ok",
            working_directory=WORKDIR, timeout_seconds=30,
            max_output_bytes=4096,
            expected_working_directory=WORKDIR)
        raw = bridge.seal(payload, self.key)
        bridge.publish(str(q / "jobs"), job_id, raw)
        return hashlib.sha256(raw).hexdigest()

    def add_claim(self, job_id: str, job_digest: str, *, q: Path | None = None,
                  claimed_at: str | None = None,
                  mtime: float | None = None) -> tuple[dict, Path]:
        q = self.queue if q is None else q
        claim = {
            "schema": "lenovo-job-claim/1", "kind": "claim", "id": job_id,
            "owner": dict(self.owner), "generation": secrets.token_hex(16),
            "claimed_at": claimed_at or self.iso(time.time()),
            "resources": [], "job_envelope_sha256": job_digest,
            "state": "owned-unknown-until-signed-result",
        }
        path = bridge.publish(str(q / "claims"), job_id,
                              bridge.seal(claim, self.key))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return claim, path

    def add_start(self, job_id: str, job_digest: str, claim: dict, *,
                  q: Path | None = None, started_at: str | None = None) -> Path:
        q = self.queue if q is None else q
        start = {
            "schema": "lenovo-job-start/1", "kind": "start", "id": job_id,
            "owner": claim["owner"], "generation": claim["generation"],
            "child_pid": 4343,
            "started_at": started_at or self.iso(time.time()),
            "resources": claim["resources"],
            "job_envelope_sha256": job_digest,
        }
        return bridge.publish(str(q / "starts"), job_id,
                              bridge.seal(start, self.key))

    def add_result(self, job_id: str, *, q: Path | None = None) -> bytes:
        q = self.queue if q is None else q
        now = self.iso(time.time())
        payload = bridge.build_result_payload(
            job_id, "completed", exit_code=0, stdout="ok",
            started_at=now, finished_at=now)
        raw = bridge.seal(payload, self.key)
        bridge.publish(str(q / "results"), job_id, raw)
        return raw

    def add_release(self, job_id: str, job_digest: str, claim: dict,
                    result_raw: bytes, *, q: Path | None = None) -> Path:
        q = self.queue if q is None else q
        release = {
            "schema": "lenovo-job-release/1", "kind": "release",
            "id": job_id, "generation": claim["generation"],
            "owner": claim["owner"],
            "job_envelope_sha256": job_digest,
            "resources": claim["resources"],
            "result_envelope_sha256": hashlib.sha256(result_raw).hexdigest(),
            "released_at": self.iso(time.time()),
        }
        return bridge.publish(str(q / "releases"), job_id,
                              bridge.seal(release, self.key))

    def add_pending(self, job_id: str, *, q: Path | None = None) -> None:
        self.add_job(job_id, q=q)

    def add_active(self, job_id: str, *, q: Path | None = None,
                   age_s: float = 0.0, with_start: bool = True) -> Path:
        q = self.queue if q is None else q
        stamp = time.time() - age_s
        digest = self.add_job(job_id, q=q)
        claim, claim_path = self.add_claim(
            job_id, digest, q=q, claimed_at=self.iso(stamp), mtime=stamp)
        if with_start:
            self.add_start(job_id, digest, claim, q=q,
                           started_at=self.iso(stamp))
        return claim_path

    def add_completed(self, job_id: str, *, q: Path | None = None,
                      claim_age_s: float = 0.0,
                      with_release: bool = True) -> None:
        q = self.queue if q is None else q
        stamp = time.time() - claim_age_s
        digest = self.add_job(job_id, q=q)
        claim, _ = self.add_claim(
            job_id, digest, q=q, claimed_at=self.iso(stamp), mtime=stamp)
        self.add_start(job_id, digest, claim, q=q,
                       started_at=self.iso(stamp))
        result_raw = self.add_result(job_id, q=q)
        if with_release:
            self.add_release(job_id, digest, claim, result_raw, q=q)

    def add_retained_claim(self, job_id: str, *, q: Path | None = None,
                           age_s: float = 0.0) -> Path:
        q = self.queue if q is None else q
        stamp = time.time() - age_s
        digest = hashlib.sha256(f"absent-job:{job_id}".encode()).hexdigest()
        _, path = self.add_claim(
            job_id, digest, q=q, claimed_at=self.iso(stamp), mtime=stamp)
        return path

    def assert_shape(self, result: dict) -> None:
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), EXPECTED_KEYS)
        self.assertIsInstance(result["measured_at"], str)
        measured = datetime.fromisoformat(result["measured_at"])
        self.assertIsNotNone(measured.tzinfo)
        self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))
        self.assertTrue(result["measured_at"].endswith("+00:00"))
        if result["pending_count"] is not None:
            for key in COUNT_KEYS:
                value = result[key]
                self.assertIs(type(value), int, (key, result))
                self.assertGreaterEqual(value, 0)
            base = result["pending_count"] + result["active_count"]
            depth = result["queue_depth"]
            self.assertTrue(base <= depth <= base + result["retained_count"])
            age = result["active_job_age_sec"]
            if age is not None:
                self.assertIsInstance(age, (int, float))
                self.assertNotIsInstance(age, bool)
                self.assertGreaterEqual(age, 0.0)

    def assert_unknown(self, result: dict) -> None:
        self.assert_shape(result)
        for key in (*COUNT_KEYS, "active_job_age_sec"):
            self.assertIsNone(result[key], (key, result))

    @staticmethod
    def snapshot(queue: Path) -> dict[str, tuple[bool, bytes | None, int]]:
        snap = {}
        for path in sorted(queue.rglob("*")):
            is_file = path.is_file()
            snap[str(path.relative_to(queue))] = (
                is_file, path.read_bytes() if is_file else None,
                path.stat().st_mtime_ns)
        return snap


class EmptyAndUnavailableTests(QueueMetricsCase):
    def test_empty_queue_reports_zero_counts_and_no_age(self) -> None:
        before = time.time()
        result = metrics.queue_metrics(self.queue)
        after = time.time()
        self.assert_shape(result)
        for key in COUNT_KEYS:
            self.assertEqual(result[key], 0, key)
        self.assertIsNone(result["active_job_age_sec"])
        observed = datetime.fromisoformat(result["measured_at"]).timestamp()
        self.assertGreaterEqual(observed, before - 1)
        self.assertLessEqual(observed, after + 1)

    def test_missing_optional_claim_start_and_release_dirs_are_empty(self) -> None:
        for folder in ("claims", "starts", "releases"):
            (self.queue / folder).rmdir()
        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        for key in COUNT_KEYS:
            self.assertEqual(result[key], 0, key)
        self.assertIsNone(result["active_job_age_sec"])

    def test_unavailable_queues_are_unknown_not_empty(self) -> None:
        missing = self.root / "missing"
        missing_jobs = self.root / "missing-jobs"
        (missing_jobs / "results").mkdir(parents=True)
        missing_results = self.root / "missing-results"
        (missing_results / "jobs").mkdir(parents=True)
        file_root = self.root / "not-a-directory"
        file_root.write_bytes(b"x")
        jobs_file = self.root / "jobs-file-queue"
        jobs_file.mkdir()
        (jobs_file / "jobs").write_bytes(b"x")
        (jobs_file / "results").mkdir()
        claims_file = self.root / "claims-file-queue"
        (claims_file / "jobs").mkdir(parents=True)
        (claims_file / "results").mkdir()
        (claims_file / "claims").write_bytes(b"not a directory")
        for bad_root in (missing, missing_jobs, missing_results, file_root,
                         jobs_file, claims_file):
            with self.subTest(root=bad_root):
                self.assert_unknown(metrics.queue_metrics(bad_root))

    def test_unreadable_scan_is_unknown_not_zeroes(self) -> None:
        self.add_active(self.new_id(), age_s=5)
        with mock.patch.object(metrics.os, "scandir",
                               side_effect=PermissionError("denied")):
            self.assert_unknown(metrics.queue_metrics(self.queue))

    def test_result_probe_failure_is_unknown_not_unfinished_or_empty(self) -> None:
        self.add_pending(self.new_id())
        with mock.patch.object(metrics, "_result_exists",
                               side_effect=PermissionError("denied")):
            self.assert_unknown(metrics.queue_metrics(self.queue))


class QueueClassificationTests(QueueMetricsCase):
    def test_busy_queue_separates_pending_active_retained_and_completed(self) -> None:
        self.add_pending(self.new_id())
        self.add_pending(self.new_id())
        self.add_active(self.new_id(), age_s=125)
        self.add_retained_claim(self.new_id(), age_s=10_000)
        self.add_completed(self.new_id(), claim_age_s=10_000)

        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(result["pending_count"], 2)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["queue_depth"], 3)
        age = result["active_job_age_sec"]
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 125)
        self.assertLess(age, 1_000)

    def test_active_claim_is_disjoint_from_retained_count(self) -> None:
        self.add_active(self.new_id(), age_s=30)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 0)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 0)
        self.assertEqual(result["queue_depth"], 1)
        self.assertGreaterEqual(result["active_job_age_sec"], 30)

    def test_claim_before_start_is_active_not_retained(self) -> None:
        self.add_active(self.new_id(), age_s=4, with_start=False)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 0)
        self.assertEqual(result["active_count"], 1)
        self.assertEqual(result["retained_count"], 0)
        self.assertEqual(result["queue_depth"], 1)
        self.assertGreaterEqual(result["active_job_age_sec"], 4)

    def test_orphan_claim_is_retained_but_not_active_or_depth(self) -> None:
        self.add_retained_claim(self.new_id(), age_s=9_000)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 0)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["retained_count"], 1)
        self.assertEqual(result["queue_depth"], 0)
        self.assertIsNone(result["active_job_age_sec"])

    def test_completed_jobs_and_their_claims_are_excluded(self) -> None:
        self.add_completed(self.new_id(), claim_age_s=9_000,
                           with_release=True)
        self.add_completed(self.new_id(), claim_age_s=9_000,
                           with_release=False)
        result = metrics.queue_metrics(self.queue)
        for key in COUNT_KEYS:
            self.assertEqual(result[key], 0, key)
        self.assertIsNone(result["active_job_age_sec"])

    def test_result_still_excludes_claim_when_job_history_is_absent(self) -> None:
        job_id = self.new_id()
        self.add_retained_claim(job_id, age_s=9_000)
        self.add_result(job_id)
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["retained_count"], 0)
        self.assertEqual(result["queue_depth"], 0)
        self.assertIsNone(result["active_job_age_sec"])

    def test_stale_lease_is_retained_in_depth_and_left_untouched(self) -> None:
        now, limit = 1_800_000_000.0, metrics.STALE_CLAIM_AGE_SECONDS
        self.assertEqual(limit, bridge.MAX_EXECUTION_TIMEOUT_SECONDS)
        self.assertEqual(metrics.MAX_SCAN_ENTRIES, 4096)
        fresh = self.add_active(self.new_id())
        stale = self.add_active(self.new_id())
        os.utime(fresh, (now - limit, now - limit))
        os.utime(stale, (now - limit - 0.25, now - limit - 0.25))
        before = self.snapshot(self.queue)
        with mock.patch.object(metrics.time, "time", return_value=now):
            result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        self.assertEqual(
            (result["active_count"], result["retained_count"],
             result["queue_depth"], result["active_job_age_sec"]),
            (1, 1, 2, 600.0))
        self.assertEqual(self.snapshot(self.queue), before)

    def test_oldest_active_claim_sets_age_relative_to_measured_at(self) -> None:
        self.add_active(self.new_id(), age_s=30)
        oldest_claim = self.add_active(self.new_id(), age_s=240)
        self.add_active(self.new_id(), age_s=90)
        self.add_retained_claim(self.new_id(), age_s=99_000)
        self.add_completed(self.new_id(), claim_age_s=99_000)
        oldest = oldest_claim.stat().st_mtime

        result = metrics.queue_metrics(self.queue)
        self.assert_shape(result)
        measured = datetime.fromisoformat(result["measured_at"]).timestamp()
        self.assertAlmostEqual(result["active_job_age_sec"], measured - oldest,
                               delta=0.01)
        self.assertGreaterEqual(result["active_job_age_sec"], 240)

    def test_future_claim_mtime_clamps_age_to_zero(self) -> None:
        claim = self.add_active(self.new_id())
        stamp = time.time() + 600
        os.utime(claim, (stamp, stamp))
        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["active_job_age_sec"], 0.0)


class BoundedHistoryAndIdsTests(QueueMetricsCase):
    def test_history_growth_does_not_change_metrics_or_scan_results_dir(self) -> None:
        pending, active, completed = self.new_id(), self.new_id(), self.new_id()
        self.add_pending(pending)
        claim = self.add_active(active, age_s=60)
        now = claim.stat().st_mtime + 60
        with mock.patch.object(metrics.time, "time", return_value=now):
            baseline = metrics.queue_metrics(self.queue)
        self.assertEqual(tuple(baseline[key] for key in COUNT_KEYS), (2, 1, 1, 0))
        self.assertEqual(baseline["active_job_age_sec"], 60)

        self.add_completed(completed, claim_age_s=50_000)
        self.add_result(self.new_id())  # History with no job or claim to discover.
        results = self.queue / "results"
        with (
            mock.patch.object(metrics.time, "time", return_value=now),
            mock.patch.object(os, "scandir", wraps=os.scandir) as scans,
            mock.patch.object(os, "listdir", side_effect=AssertionError("listdir")),
            mock.patch.object(os, "stat", wraps=os.stat) as stats,
            mock.patch("builtins.open", side_effect=AssertionError("open")),
            mock.patch("io.open", side_effect=AssertionError("io.open")),
        ):
            result = metrics.queue_metrics(self.queue)

        self.assertEqual(result, baseline)
        self.assertCountEqual(
            [Path(call.args[0]) for call in scans.call_args_list],
            [self.queue / "jobs", self.queue / "claims"])
        # Count actual result file probes, including duplicate job/claim ids.
        paths = [Path(call.args[0]) for call in stats.call_args_list]
        self.assertCountEqual(
            [path for path in paths if path.parent == results],
            [results / f"{job_id}.json" for job_id in (pending, active, completed)])

    def test_hard_cap_counts_every_entry_and_overflow_returns_unknown(self) -> None:
        self.add_pending(self.new_id())
        # Three irrelevant entries consume the shared per-call budget.
        (self.queue / "jobs" / f".{self.new_id()}.tmp").write_bytes(b"tmp")
        (self.queue / "jobs" / "notes.txt").write_bytes(b"not a job")
        (self.queue / "jobs" / f"{self.new_id().upper()}.json").write_bytes(
            b"non-canonical id")
        with mock.patch.object(metrics, "MAX_SCAN_ENTRIES", 4):
            at_cap = metrics.queue_metrics(self.queue)
            self.assert_shape(at_cap)
            self.assertEqual(at_cap["pending_count"], 1)
            self.assertEqual(at_cap["queue_depth"], 1)
            (self.queue / "claims" / "late.tmp").write_bytes(b"fifth entry")
            self.assert_unknown(metrics.queue_metrics(self.queue))

    def test_hard_cap_overflow_with_only_canonical_records_returns_unknown(self) -> None:
        self.add_active(self.new_id(), age_s=10)  # one jobs + one claims entry
        with mock.patch.object(metrics, "MAX_SCAN_ENTRIES", 2):
            at_cap = metrics.queue_metrics(self.queue)
            self.assertEqual(at_cap["active_count"], 1)
            self.assertEqual(at_cap["retained_count"], 0)
            self.add_pending(self.new_id())  # third canonical entry
            self.assert_unknown(metrics.queue_metrics(self.queue))

    def test_real_ids_are_required_and_noncanonical_files_are_ignored(self) -> None:
        valid_id = self.new_id()
        self.add_pending(valid_id)
        jobs = self.queue / "jobs"
        (jobs / f"{self.new_id().upper()}.json").write_bytes(b"uppercase")
        (jobs / f"{self.new_id()[:-1]}.json").write_bytes(b"too short")
        (jobs / f"{self.new_id()}0.json").write_bytes(b"too long")
        (jobs / ("g" * 32 + ".json")).write_bytes(b"not hex")
        (jobs / f".{self.new_id()}.abc.tmp").write_bytes(b"publish temp")
        (jobs / "notes.json").write_bytes(b"not an id")
        (jobs / f"{self.new_id()}.json").mkdir()
        (self.queue / "claims" / f"{valid_id}.json").mkdir()
        (self.queue / "results" / f"{valid_id}.json").mkdir()

        result = metrics.queue_metrics(self.queue)
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["retained_count"], 0)
        self.assertEqual(result["queue_depth"], 1)
        self.assertIsNone(result["active_job_age_sec"])


class QueueIndependenceTests(QueueMetricsCase):
    def test_primary_and_secondary_metrics_are_isolated(self) -> None:
        primary = self.new_queue("primary")
        secondary = self.new_queue("secondary")
        self.add_pending(self.new_id(), q=primary)
        self.add_active(self.new_id(), q=primary, age_s=900)
        self.add_retained_claim(self.new_id(), q=primary, age_s=5_000)
        self.add_pending(self.new_id(), q=secondary)

        p1 = metrics.queue_metrics(primary)
        s1 = metrics.queue_metrics(secondary)
        self.assertEqual((p1["pending_count"], p1["active_count"],
                          p1["retained_count"]), (1, 0, 2))
        self.assertEqual(p1["queue_depth"], 2)
        self.assertEqual((s1["pending_count"], s1["active_count"],
                          s1["retained_count"]), (1, 0, 0))
        self.assertIsNone(p1["active_job_age_sec"])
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
