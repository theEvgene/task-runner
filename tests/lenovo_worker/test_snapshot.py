"""Admission order for a fixed snapshot with lazy signed preparation."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_execution_cap import worker

ownership = worker.job_ownership


class SnapshotTests(unittest.TestCase):
    def batch(self, slots, execute):
        self.events = []

        def prepare(queue, key, name):
            self.events.append("read " + name)
            if name == "bad":
                return "refused"
            return SimpleNamespace(job_id=name, resources=(name[0],))

        def claim(queue, job, *args):
            self.events.append("claim " + job.job_id)
            return "claimed"

        with patch.object(ownership, "pending", return_value=[
                "a1", "a2", "b1", "bad", "a3"]) as scan:
            counts = ownership.run_batch(
                None, b"", slots, None, prepare, claim,
                lambda q, k, job, *args: execute(job.job_id),
                worker.time.monotonic)
        scan.assert_called_once()
        self.assertEqual(self.events[:2], ["read a1", "claim a1"])
        self.assertEqual(counts["refused"], 1)
        return counts

    def test_fifo_and_complete_snapshot(self):
        counts = self.batch(1, lambda name: "sealed")
        self.assertEqual(counts["sealed"], 4)
        self.assertEqual(self.events, [
            "read a1", "claim a1", "read a2", "claim a2", "read b1",
            "claim b1", "read bad", "read a3", "claim a3"])

    def test_unknown_stops_claims_but_counts_unread_refusals(self):
        counts = self.batch(1, lambda name: "unknown")
        self.assertEqual(counts["unknown"], 1)
        self.assertEqual(self.events[2:], [
            "read a2", "read b1", "read bad", "read a3"])

    def test_disjoint_job_can_pass_blocked_fifo(self):
        neighbor = threading.Event()

        def execute(name):
            if name == "a1" and not neighbor.wait(2):
                return "failed"
            if name == "b1":
                neighbor.set()
            return "sealed"

        counts = self.batch(2, execute)
        self.assertEqual(counts["sealed"], 4)
        self.assertEqual([e for e in self.events if e.startswith("claim")],
                         ["claim a1", "claim b1", "claim a2", "claim a3"])
