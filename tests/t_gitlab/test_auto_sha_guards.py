"""Offline safety tests for auto-merge snapshot refresh guards.

The engine may refresh a changed head SHA or resolvable-thread snapshot with one
settling tick, and recovers legacy recoverable pauses. Refresh paths stay
fail-closed: excluded rows, rows with an unresolved pending write marker, and
rows paused for an unrelated reason must never be refreshed, resumed, or merged
implicitly.
"""

from __future__ import annotations

import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_auto_engine import (  # noqa: E402
    BaseEngineTest,
    FakeProvider,
    FakeStore,
    SHA_A,
    SHA_B,
    URL1,
    make_state,
    new_row,
)
from t_gitlab import auto_engine  # noqa: E402


def raw_threads(threads):
    return json.dumps(threads, sort_keys=True, separators=(",", ":"))


@patch.object(auto_engine, "_manual_waiting", new=lambda url: False)
class ShaRefreshTests(BaseEngineTest):
    def test_draft_does_not_consume_refresh_cycle(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.setUp()
                state = self.provider.states[URL1]
                state.update(sha=SHA_A, approved=False)
                self.tick(1000)
                if legacy:
                    self.store.data[URL1].update(status="paused", paused_reason="sha_changed")
                state.update(sha=SHA_B, eligible=False, approved=False)
                self.tick(1300)
                self.assertEqual(self.store.data[URL1]["sha"], SHA_A)
                state.update(eligible=True, approved=True, ci_passed=True)
                self.tick(1600)
                self.assertEqual(self.store.data[URL1]["sha"], SHA_B)
                self.assertEqual(self.provider.perform_calls, [])
                self.tick(1900)
                self.assertEqual(self.actions(), [("merge", URL1, None)])

    def test_sha_drift_refreshes_once_then_requires_current_approval_ci_and_merges(self):
        self.provider.states[URL1]["approved"] = False
        self.tick(1000)
        self.assertEqual(self.store.data[URL1]["sha"], SHA_A)
        # New head SHA is already ready in the snapshot, but the drift tick
        # must only refresh the tracked SHA without merging or any other write.
        self.provider.states[URL1].update(sha=SHA_B, approved=True, ci_passed=True)
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        row = self.store.data[URL1]
        self.assertEqual((row["status"], row["sha"], row.get("paused_reason")), ("active", SHA_B, None))
        self.assertIsNone(row["pending"])
        # Current-SHA approvals and CI are both still required after refresh.
        self.provider.states[URL1]["approved"] = False
        self.tick(1600)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual((self.store.data[URL1]["status"], self.store.data[URL1]["sha"]), ("active", SHA_B))
        self.provider.states[URL1]["approved"], self.provider.states[URL1]["ci_passed"] = True, False
        self.tick(1900)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual((self.store.data[URL1]["status"], self.store.data[URL1]["sha"]), ("active", SHA_B))
        # With current approvals and CI present, the next tick merges the new SHA.
        self.provider.states[URL1]["ci_passed"] = True
        self.tick(2200)
        self.assertEqual(self.actions(), [("merge", URL1, None)])
        self.assertEqual((self.store.data[URL1]["status"], self.store.data[URL1]["sha"]), ("merged", SHA_B))
        self.assertIsNone(self.store.data[URL1]["pending"])


@patch.object(auto_engine, "_manual_waiting", new=lambda url: False)
class ShaRefreshGuardTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.provider = FakeProvider({URL1: make_state()})
        self.lock_calls = []

    def tick(self, now=1000):
        @contextmanager
        def fake_lock(url, manual=False):
            self.lock_calls.append((url, manual))
            yield True

        with patch.object(auto_engine, "_mr_lock", fake_lock):
            return auto_engine.tick(self.store, self.provider, now)

    def install_row(self, **fields):
        row = new_row(URL1)
        row.update({
            "status": "active",
            "sha": SHA_A,
            "threads": raw_threads({"t1": "d1"}),
        })
        row.update(fields)
        self.store.data[URL1] = row
        return row

    def assert_pending_marker_preserved(self, original):
        pending = self.store.data[URL1]["pending"]
        self.assertIsNotNone(pending)
        self.assertEqual(
            json.loads(pending) if isinstance(pending, str) else pending,
            original,
        )

    def test_active_row_with_simultaneous_sha_and_discussion_drift_refreshes_once(self):
        drift_cases = (
            ("digest_changed", {"t1": "d1"}, {"t1": "d2"}),
            ("new_thread", {"t1": "d1"}, {"t1": "d1", "t2": "d2"}),
            ("thread_removed", {"t1": "d1"}, {}),
        )
        for label, initial_threads, drifted_threads in drift_cases:
            with self.subTest(label=label):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.provider.states[URL1] = make_state(
                    sha=SHA_A, eligible=False,
                    threads=dict(initial_threads), all_threads=dict(initial_threads),
                )
                self.tick(1000)
                row = self.store.data[URL1]
                self.assertEqual(row["sha"], SHA_A)
                self.assertEqual(row["status"], "active")
                self.assertEqual(json.loads(row["threads"]), initial_threads)

                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True,
                    threads=dict(drifted_threads), all_threads=dict(drifted_threads),
                )
                summary = self.tick(1300)
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.perform_calls, [])
                row = self.store.data[URL1]
                self.assertEqual((row["status"], row.get("paused_reason")), ("active", None))
                self.assertEqual(row["sha"], SHA_B)
                self.assertEqual(json.loads(row["threads"]), drifted_threads)
                self.assertEqual(json.loads(row["all_threads"]), drifted_threads)
                self.tick(1600)
                self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_paused_sha_changed_row_with_simultaneous_discussion_drift_recovers(self):
        for label, drifted_threads in (
            ("digest_changed", {"t1": "d2"}),
            ("new_thread", {"t1": "d1", "t2": "d2"}),
            ("thread_removed", {}),
        ):
            with self.subTest(label=label):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.install_row(status="paused", paused_reason="sha_changed")
                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True,
                    threads=dict(drifted_threads), all_threads=dict(drifted_threads),
                )
                summary = self.tick()
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.perform_calls, [])
                row = self.store.data[URL1]
                self.assertEqual((row["status"], row.get("paused_reason")), ("active", None))
                self.assertEqual(row["sha"], SHA_B)
                self.assertEqual(json.loads(row["threads"]), drifted_threads)
                self.tick(1300)
                self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_legacy_threads_changed_and_target_drift_pauses_recover(self):
        for reason in ("threads_changed", "target_drift"):
            with self.subTest(reason=reason):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.install_row(status="paused", paused_reason=reason)
                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True, threads={}, all_threads={},
                )
                summary = self.tick()
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.perform_calls, [])
                row = self.store.data[URL1]
                self.assertEqual((row["status"], row.get("paused_reason")), ("active", None))
                self.assertEqual(row["sha"], SHA_B)
                self.assertEqual(json.loads(row["threads"]), {})
                self.assertEqual(json.loads(row["all_threads"]), {})
                self.tick(1300)
                self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_legacy_target_drift_row_waits_for_target_before_recovery(self):
        self.store.configure(resolve_discussions=True)
        self.install_row(status="paused", paused_reason="target_drift")
        self.provider.states[URL1] = make_state(
            sha=SHA_B, eligible=True, target_branch="release", threads={}, all_threads={},
        )
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.provider.perform_calls, [])
        row = self.store.data[URL1]
        self.assertEqual((row["status"], row["paused_reason"], row["sha"]), ("paused", "target_drift", SHA_A))
        self.provider.states[URL1]["target_branch"] = "main"
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        row = self.store.data[URL1]
        self.assertEqual((row["status"], row.get("paused_reason")), ("active", None))
        self.tick(1600)
        self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_excluded_rows_never_refresh_or_resume(self):
        for label, fields in (
            ("active_excluded", {"status": "active", "excluded": True}),
            (
                "paused_sha_changed_excluded",
                {
                    "status": "paused",
                    "paused_reason": "sha_changed",
                    "excluded": True,
                },
            ),
        ):
            with self.subTest(label=label):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.install_row(**fields)
                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True, threads={"t1": "d1"},
                )
                summary = self.tick()
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.inspect_calls, [])
                self.assertEqual(self.provider.perform_calls, [])
                self.assertEqual(self.store.update_calls, [])
                row = self.store.data[URL1]
                self.assertIs(row["excluded"], True)
                self.assertEqual(row["status"], fields["status"])
                self.assertEqual(row["sha"], SHA_A)
                if "paused_reason" in fields:
                    self.assertEqual(row["paused_reason"], fields["paused_reason"])

    def test_pending_rows_keep_marker_and_never_refresh_under_sha_drift(self):
        merge_marker = {
            "action": "merge",
            "sha": SHA_A,
            "target_branch": "main",
            "threads": {},
            "at": 900,
        }
        resolve_marker = {
            "action": "resolve",
            "discussion_id": "t1",
            "sha": SHA_A,
            "target_branch": "main",
            "threads": {"t1": "d1"},
            "at": 900,
        }
        cases = (
            (
                "active_pending_merge",
                {"status": "active", "threads": raw_threads({})},
                merge_marker,
                {"t1": "d1"},
            ),
            (
                "paused_pending_merge",
                {
                    "status": "paused",
                    "paused_reason": "sha_changed",
                    "threads": raw_threads({}),
                },
                merge_marker,
                {"t1": "d1"},
            ),
            (
                "active_pending_resolve",
                {"status": "active"},
                resolve_marker,
                {"t1": "d1"},
            ),
            (
                "paused_pending_resolve",
                {"status": "paused", "paused_reason": "sha_changed"},
                resolve_marker,
                {"t1": "d1"},
            ),
        )
        for label, fields, marker, snapshot_threads in cases:
            with self.subTest(label=label):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.install_row(
                    pending=json.dumps(marker, sort_keys=True, separators=(",", ":")),
                    **fields,
                )
                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True, approved=True,
                    threads=snapshot_threads,
                )
                summary = self.tick()
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.perform_calls, [])
                row = self.store.data[URL1]
                self.assertEqual(row["status"], "paused")
                self.assertEqual(row["sha"], SHA_A)
                self.assert_pending_marker_preserved(marker)

    def test_unrelated_paused_rows_are_not_refreshed_or_resumed(self):
        for reason in (
            "unexpected_change",
            "unexpected_snapshot",
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.store.configure(resolve_discussions=True)
                self.install_row(status="paused", paused_reason=reason)
                self.provider.states[URL1] = make_state(
                    sha=SHA_B, eligible=True, threads={"t1": "d1"},
                )
                summary = self.tick()
                self.assertTrue(summary["ok"])
                self.assertEqual(self.provider.perform_calls, [])
                self.assertEqual(self.store.update_calls, [])
                row = self.store.data[URL1]
                self.assertEqual(row["status"], "paused")
                self.assertEqual(row["paused_reason"], reason)
                self.assertEqual(row["sha"], SHA_A)
                self.assertEqual(json.loads(row["threads"]), {"t1": "d1"})


if __name__ == "__main__":
    unittest.main()
