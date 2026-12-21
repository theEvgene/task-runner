"""Offline contract tests for operation-timings/1 with known intervals."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) in sys.path:
    sys.path.remove(str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS))

import operation_timings as ot  # noqa: E402

try:
    from operation_timings_integration import OperationTimingsIntegrationTests  # noqa: E402,F401
except ModuleNotFoundError:
    from tests.operation_timings_integration import OperationTimingsIntegrationTests  # noqa: E402,F401

BASE = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def ev(**kw):
    data = {
        "run_id": "run-1",
        "op_id": "op-1",
        "attempt_id": "1",
        "action_type": "stage",
        "tool": "t-lan",
        "host": "dell",
        "started_at": ts(0),
        "duration_ms": 1000,
        "outcome": "ok",
    }
    data.update(kw)
    return data


class OperationTimingsTests(unittest.TestCase):
    def test_sequential_and_parallel_intervals_not_double_counted(self):
        events = [
            ev(op_id="op-1", stage="lenovo_exec", host="lenovo", started_at=ts(5), duration_ms=10000),
            # Nested/parallel external reads inside one execution overlap; union = 6000ms.
            ev(op_id="op-2", stage="external_request", action_type="jira:read", resource_key="LEL-1",
               started_at=ts(6), duration_ms=4000),
            ev(op_id="op-3", stage="external_request", action_type="jira:read", resource_key="LEL-2",
               started_at=ts(8), duration_ms=4000),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["stages"]["lenovo_exec"]["measured_ms"], 10000.0)
        self.assertEqual(summary["stages"]["external_request"]["measured_ms"], 6000.0)
        self.assertEqual(summary["elapsed_ms"], 10000.0)
        self.assertEqual(summary["covered_ms"], 10000.0)
        self.assertEqual(summary["uncovered_gap_ms"], 0.0)

    def test_queue_auth_external_retry_and_result_return_categories(self):
        events = [
            ev(op_id="op-1", stage="submission", host="dell", started_at=ts(0), duration_ms=1000),
            ev(op_id="op-1", stage="queue_wait", host="lenovo", started_at=ts(1), duration_ms=30000),
            ev(op_id="op-1", stage="lenovo_exec", host="lenovo", started_at=ts(31), duration_ms=5000),
            ev(op_id="op-1", stage="auth", host="lenovo", started_at=ts(36), duration_ms=2000),
            ev(op_id="op-1", stage="external_request", action_type="jira:get-issue", resource_key="LEL-1",
               started_at=ts(38), duration_ms=3000),
            ev(op_id="op-1", stage="retry", action_type="retry:external", started_at=ts(41), duration_ms=1000),
            ev(op_id="op-1", stage="result_return", host="dell", started_at=ts(42), duration_ms=2000),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["retries"], 1)
        self.assertEqual(summary["stages"]["queue_wait"]["measured_ms"], 30000.0)
        self.assertEqual(summary["stages"]["auth"]["measured_ms"], 2000.0)
        self.assertEqual(summary["stages"]["result_return"]["measured_ms"], 2000.0)
        self.assertEqual(summary["elapsed_ms"], 44000.0)
        kinds = {item["kind"] for item in summary["measured_reasons"]}
        self.assertIn("long_wait", kinds)
        self.assertFalse(summary["incomplete"])

    def test_repeated_reads_auth_and_hypotheses_separated(self):
        events = [
            ev(op_id="op-1", stage="auth", action_type="auth", started_at=ts(0), duration_ms=1000),
            ev(op_id="op-1", stage="auth", action_type="auth", started_at=ts(1), duration_ms=1000),
            ev(op_id="op-1", stage="external_request", action_type="jira:read-issue", resource_key="LEL-1",
               started_at=ts(2), duration_ms=2000),
            ev(op_id="op-1", stage="external_request", action_type="jira:read-issue", resource_key="LEL-1",
               started_at=ts(4), duration_ms=2000),
            ev(op_id="op-1", stage="external_request", action_type="jira:read-issue", resource_key="LEL-2",
               started_at=ts(6), duration_ms=2000),
        ]
        summary = ot.summarize(events, run_id="run-1")
        kinds = {item["kind"] for item in summary["measured_reasons"]}
        self.assertEqual(kinds, {"repeated_read", "repeated_authorization"})
        repeated = next(i for i in summary["measured_reasons"] if i["kind"] == "repeated_read")
        self.assertEqual(repeated["details"], [{"resource_key": "LEL-1", "count": 2}])
        hypothesis_kinds = {item["kind"] for item in summary["hypotheses"]}
        self.assertIn("caching_candidate", hypothesis_kinds)
        self.assertIn("parallelizable_sequence", hypothesis_kinds)
        self.assertTrue(all(item.get("hypothesis") is True for item in summary["hypotheses"]))

    def test_timeout_recovery_by_original_id_is_not_new_submission(self):
        events = [
            ev(op_id="op-orig", stage="submission", job_id="a" * 32, started_at=ts(0), duration_ms=500),
            ev(op_id="op-orig", stage="queue_wait", job_id="a" * 32, started_at=ts(0.5), duration_ms=1000),
            ev(op_id="op-orig", stage="submission", job_id="a" * 32, started_at=ts(5), duration_ms=100,
               outcome="timeout", error_code="bridge_wait_timeout"),
            ev(op_id="op-orig", stage="result_return", job_id="a" * 32, started_at=ts(6), duration_ms=500,
               recovered=True, recovered_from="op-orig", outcome="ok"),
            ev(op_id="op-orig", stage="submission", job_id="a" * 32, started_at=ts(7), duration_ms=100,
               resolved_from_unknown=True, resumed=True),
            ev(op_id="op-orig", stage="submission", job_id="a" * 32, started_at=ts(8), duration_ms=100,
               cached=True, reconciled=True),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["recoveries"], 3)
        self.assertTrue(summary["recovery_is_not_new_submission"])

    def test_cached_recovery_alone_is_not_counted_as_submission(self):
        events = [
            ev(op_id="op-cache", stage="submission", job_id="c" * 32,
               started_at=ts(0), duration_ms=100, cached=True, recovered_from="op-orig"),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["calls"], 0)
        self.assertEqual(summary["recoveries"], 1)
        self.assertEqual(summary["job_ids"], ["c" * 32])
    def test_cross_host_without_measured_offset_marks_unknown_clock_skew(self):
        events = [
            ev(op_id="op-1", stage="queue_wait", host="dell", job_id="j1",
               started_at=ts(0), duration_ms=1000),
            ev(op_id="op-1", stage="lenovo_exec", host="lenovo", job_id="j1",
               started_at=ts(1), duration_ms=2000),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["clock_skew"]["status"], "unknown")
        self.assertFalse(summary["clock_skew"]["measured"])
        self.assertFalse(summary["clock_skew"]["detected"])
        self.assertIn("unknown", summary["clock_skew"]["note"].lower())
        self.assertEqual(summary["stages"]["lenovo_exec"]["measured_ms"], 2000.0)

    def test_clock_skew_and_incomplete_data_explicit(self):
        events = [
            ev(op_id="op-1", stage="lenovo_exec", host="lenovo", job_id="j1",
               started_at=ts(10), duration_ms=5000, clock_skew_ms=4000),
            ev(op_id="op-1", stage="result_return", host="dell", job_id="j1",
               started_at=ts(12), duration_ms=1000),
            ev(op_id="op-1", stage="external_request", action_type="jira:read", started_at=None,
               duration_ms=None),
            {"run_id": "run-1", "op_id": "op-bad", "action_type": "x", "duration_ms": -5},
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertTrue(summary["clock_skew"]["detected"])
        self.assertGreaterEqual(len(summary["clock_skew"]["samples"]), 1)
        self.assertTrue(summary["incomplete"])
        self.assertEqual(len(summary["unknown_intervals"]), 2)

    def test_stage_timings_accepts_iso_worker_marks_on_same_clock(self):
        saved_path = list(sys.path)
        try:
            sys.path.insert(0, str(SCRIPTS / "lan_bridge"))
            import wait as bridge_wait
            stages = bridge_wait.stage_timings({
                "started_at": "2026-12-22T10:00:00.000Z",
                "finished_at": "2026-12-22T10:00:12.500Z",
            })
        finally:
            sys.path[:] = saved_path
        self.assertEqual(stages["exec_s"], 12.5)
        self.assertEqual(stages["queue_s"], "unknown")
        self.assertEqual(stages["delivery_s"], "unknown")

    def test_incomplete_summary_reports_unknown_count(self):
        events = [
            ev(op_id="op-1", stage="queue_wait", started_at=None, duration_ms=None),
            ev(op_id="op-1", stage="queue_wait", started_at=ts(0), duration_ms=1000),
        ]
        summary = ot.summarize(events, run_id="run-1")
        self.assertEqual(summary["stages"]["queue_wait"]["measured_ms"], 1000.0)
        self.assertEqual(summary["stages"]["queue_wait"]["unknown_count"], 1)
        self.assertTrue(summary["incomplete"])

    def test_redaction_no_bodies_bounded_storage_and_disabled_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            event = ev(stage="external_request", action_type="jira:read", resource_key="LEL-1")
            event.update({
                "password": "super-secret",
                "token": "abc123",
                "body": "corporate payload content",
                "response": "raw response body",
                "request": {"url": "https://example.test?token=abc123"},
                "resource_key": "https://user:token=abc@example.test/body",
                "op_id": "op-1",
            })
            path = ot.append_event(event, path=journal)
            self.assertEqual(path, journal)
            text = journal.read_text(encoding="utf-8")
            self.assertNotIn("super-secret", text)
            self.assertNotIn("abc123", text)
            self.assertNotIn("corporate payload content", text)
            self.assertNotIn("raw response body", text)
            stored = json.loads(text.splitlines()[0])
            self.assertNotIn("body", stored)
            self.assertNotIn("response", stored)
            self.assertNotIn("request", stored)
            self.assertTrue(stored["resource_key"].startswith("sha:"))
            # Bounded retention keeps only the newest events within caps.
            old_cap = ot.MAX_EVENTS
            try:
                ot.MAX_EVENTS = 3
                for i in range(5):
                    ot.append_event(ev(op_id=f"op-{i}", stage="auth", started_at=ts(i),
                                       duration_ms=100), path=journal)
            finally:
                ot.MAX_EVENTS = old_cap
            lines = journal.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual([json.loads(l)["op_id"] for l in lines], ["op-2", "op-3", "op-4"])
            # Unwritable path must never raise or change operation results.
            self.assertIsNone(ot.append_event(ev(), path=Path(tmp) / "events.jsonl" / "nested"))
            os.environ["T_OPERATION_TIMINGS"] = "0"
            try:
                self.assertIsNone(ot.append_event(ev(), path=Path(tmp) / "off.jsonl"))
                self.assertFalse((Path(tmp) / "off.jsonl").exists())
            finally:
                os.environ.pop("T_OPERATION_TIMINGS", None)
