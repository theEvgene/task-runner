"""Offline regression tests for auto-merge review findings."""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_auto_engine import (  # noqa: E402
    FakeProvider, FakeStore, SHA_A, SHA_B, URL1, make_state, new_row,
)
from test_auto_provider import (  # noqa: E402
    COMPLETE, ENC, FakeProviderGitLab, HOST, IID, PROJECT, SHA1, SHA2, TARGET_TIP,
    URL, thread,
)
from t_gitlab import auto_engine, auto_runtime  # noqa: E402
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import ScopeChanged, Store  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, TGitlabError  # noqa: E402


class ProviderFindingTests(unittest.TestCase):
    def setUp(self):
        self.reset_fake()
        p = mock.patch("t_gitlab.devplatform.read_devplatform",
                       side_effect=lambda *a: self.fake.read_devplatform(*a))
        p.start()
        self.addCleanup(p.stop)

    def reset_fake(self):
        self.fake = FakeProviderGitLab()
        self.provider = Provider(self.fake)

    def config(self, **over):
        c = {"host": HOST, "project": PROJECT, "target_branch": "main", "observe_only": False,
             "resolve_discussions": True, "enabled": True, "user_id": 42}
        c.update(over)
        return c

    def mutate_on_mr_get(self, nth, change):
        original = self.fake.get
        count = {"n": 0}
        prefix = f"/projects/{ENC}/merge_requests/{IID}"

        def get(host, path):
            result = original(host, path)
            if path.split("?", 1)[0] == prefix:
                count["n"] += 1
                if count["n"] == nth:
                    change(result)
            return result

        self.fake.get = get

    def expect(self, code, fn, *a, **kw):
        with self.assertRaises(TGitlabError) as caught:
            fn(*a, **kw)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_merge_and_rebase_core_prewrite_get_validation(self):
        cases = (
            ("target_branch", "release", "auto_target_drift"),
            ("draft", True, "auto_not_eligible"),
            ("sha", SHA2, "auto_head_drift"),
        )
        for field, value, code in cases:
            with self.subTest(field=field):
                self.reset_fake()
                snapshot = self.provider.inspect(URL, self.config())
                self.mutate_on_mr_get(3, lambda mr, f=field, v=value: mr.__setitem__(f, v))
                self.expect(code, self.provider.perform, "merge", URL, self.config(), snapshot)
                self.assertEqual(self.fake.put_calls, [])
        for field, value, code in (
            ("target_branch", "release", "auto_target_drift"),
            ("draft", True, "auto_not_eligible"),
            ("detailed_merge_status", "mergeable", "auto_rebase_not_needed"),
            ("sha", SHA2, "auto_head_drift"),
        ):
            with self.subTest(rebase=field):
                self.reset_fake()
                self.fake.mr["detailed_merge_status"] = "need_rebase"
                self.fake.ancestors.discard((TARGET_TIP, SHA1))
                snapshot = self.provider.inspect(URL, self.config())
                self.assertTrue(snapshot["need_rebase"])
                self.mutate_on_mr_get(3, lambda mr, f=field, v=value: mr.__setitem__(f, v))
                self.expect(code, self.provider.perform, "rebase", URL, self.config(), snapshot)
                self.assertEqual(self.fake.rebase_calls, [])
                self.assertEqual(self.fake.put_calls, [])

    def test_guard_rechecked_at_put_boundary_for_all_actions(self):
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        for action, did in (("resolve", "d1"), ("merge", "d1")):
            with self.subTest(action=action):
                self.fake.put_calls.clear()
                self.fake.resolve_calls.clear()
                self.fake.merge_calls.clear()
                if action == "resolve":
                    snapshot = self.provider.inspect(URL, self.config())
                else:
                    self.fake.discussions = {"d1": thread("d1", resolved=True)}
                    snapshot = self.provider.inspect(URL, self.config())
                calls = []

                def guard():
                    calls.append(1)
                    return len(calls) == 1

                err = self.expect("auto_cancelled", self.provider.perform,
                                  action, URL, self.config(), snapshot, did, guard=guard)
                self.assertIs(err.details.get("mutation_attempted"), False)
                self.assertEqual(self.fake.put_calls, [])
        self.fake.discussions = {}
        self.fake.mr["detailed_merge_status"] = "need_rebase"
        self.fake.ancestors.discard((TARGET_TIP, SHA1))
        snapshot = self.provider.inspect(URL, self.config())
        calls = []

        def guard():
            calls.append(1)
            return len(calls) == 1

        err = self.expect("auto_cancelled", self.provider.perform,
                          "rebase", URL, self.config(), snapshot, guard=guard)
        self.assertIs(err.details.get("mutation_attempted"), False)
        self.assertEqual(self.fake.put_calls, [])

    def test_merge_readback_target_drift_is_rejected(self):
        snapshot = self.provider.inspect(URL, self.config())
        original = self.fake.get

        def get(host, path):
            result = original(host, path)
            if isinstance(result, dict) and result.get("state") == "merged":
                result = {**result, "target_branch": "release"}
            return result

        self.fake.get = get
        err = self.expect("auto_target_drift", self.provider.perform,
                          "merge", URL, self.config(), snapshot)
        self.assertIs(err.details.get("mutation_attempted"), True)
        self.assertEqual(len(self.fake.merge_calls), 1)


def lock_tick(store, provider, now=1000, tracker=None):
    depth = {"n": 0}

    @contextmanager
    def lock(url, manual=False):
        depth["n"] += 1
        if tracker is not None:
            tracker.append(depth["n"])
        try:
            yield True
        finally:
            depth["n"] -= 1

    with mock.patch.object(auto_engine, "_mr_lock", lock):
        result = auto_engine.tick(store, provider, now)
    return result, depth["n"]


class ScopedStore(FakeStore):
    def scope(self):
        from t_gitlab.auto_store import scope_for_config
        return scope_for_config(self.config())

    def _check(self, scope):
        if scope is not None and scope != self.scope(): raise ScopeChanged("scope changed")

    def reconcile(self, urls, now, scope=None):
        self._check(scope); return super().reconcile(urls, now, scope=scope)

    def get(self, url, scope=None):
        self._check(scope); return super().get(url, scope=scope)

    def update(self, url, scope=None, **fields):
        self._check(scope); return super().update(url, scope=scope, **fields)

    def rows(self, scope=None):
        self._check(scope); return super().rows(scope=scope)

    def history(self, limit=50, scope=None):
        self._check(scope); return super().history(limit, scope=scope)

    def event(self, url, kind, now, scope=None):
        self._check(scope); return super().event(url, kind, now, scope=scope)


class EngineFindingTests(unittest.TestCase):
    def row_with_pending(self, store, pending, **fields):
        row = new_row(URL1)
        row.update(status="active", sha=SHA_A, threads="{}", pending=json.dumps(pending), **fields)
        store.data[URL1] = row
        return row

    def test_pending_resolve_requires_all_threads_digest_proof(self):
        marker = {"action": "resolve", "discussion_id": "t1", "sha": SHA_A,
                  "target_branch": "main", "threads": {"t1": "digest-1"}, "at": 900}
        for all_threads, reason in (({"t1": "other"}, "unexpected_change"), ({}, "unexpected_change")):
            with self.subTest(all_threads=all_threads):
                store = FakeStore()
                provider = FakeProvider({URL1: make_state(threads={}, all_threads=all_threads)})
                self.row_with_pending(store, marker)
                summary, _ = lock_tick(store, provider)
                self.assertTrue(summary["ok"])
                self.assertEqual(provider.perform_calls, [])
                self.assertEqual(store.data[URL1]["status"], "paused")
                self.assertEqual(store.data[URL1]["paused_reason"], reason)
                self.assertIsNotNone(store.data[URL1]["pending"])
        store = FakeStore()
        provider = FakeProvider({URL1: make_state(threads={}, all_threads={"t1": "digest-1"})})
        self.row_with_pending(store, marker)
        summary, _ = lock_tick(store, provider)
        self.assertTrue(summary["ok"])
        self.assertEqual(store.data[URL1]["status"], "merged")
        self.assertIsNone(store.data[URL1]["pending"])

    def test_absent_pending_merge_readback_and_verification(self):
        marker = {"action": "merge", "sha": SHA_A, "target_branch": "main",
                  "threads": {}, "at": 900}
        store = FakeStore()
        provider = FakeProvider({URL1: make_state(merged=True, threads={})})
        provider.discover = lambda cfg: []
        self.row_with_pending(store, marker, absent_since=500)
        summary, _ = lock_tick(store, provider)
        self.assertTrue(summary["ok"])
        self.assertEqual(provider.perform_calls, [])
        self.assertEqual(store.data[URL1]["status"], "merged")
        self.assertIsNone(store.data[URL1]["pending"])
        self.assertIsNone(store.data[URL1]["absent_since"])

        for overrides, expected in (
            ({"sha": SHA_B}, ("paused", "unexpected_change")),
            ({"threads": {"t1": "changed"}}, ("paused", "unexpected_change")),
            ({"target_branch": "release"}, ("active", None)),
        ):
            with self.subTest(overrides=overrides):
                store = FakeStore()
                state = {**make_state(merged=True, threads={}), **overrides}
                provider = FakeProvider({URL1: state})
                provider.discover = lambda cfg: []
                self.row_with_pending(store, marker, absent_since=500)
                summary, _ = lock_tick(store, provider)
                self.assertTrue(summary["ok"])
                self.assertEqual(provider.perform_calls, [])
                self.assertEqual(
                    (store.data[URL1]["status"], store.data[URL1].get("paused_reason")),
                    expected,
                )
                self.assertIsNotNone(store.data[URL1]["pending"])

    def test_engine_binds_scope_and_rejects_stale_updates(self):
        store = ScopedStore()
        provider = FakeProvider({URL1: make_state()})
        provider.on_perform = lambda action, url, did: store.configure(host="other.example")
        summary, _ = lock_tick(store, provider)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["blocked"], "scope_changed")
        self.assertNotEqual(store.data[URL1].get("status"), "merged")
        self.assertIsNotNone(store.data[URL1].get("pending"))

    def test_row_holds_mr_lock_before_inspect_through_mutation(self):
        store = FakeStore()
        provider = FakeProvider({URL1: make_state()})
        seen, tracker = [], []
        original_inspect, original_perform = provider.inspect, provider.perform

        def inspect(url, config):
            seen.append(len(tracker))
            return original_inspect(url, config)

        def perform(*a, **kw):
            seen.append(len(tracker))
            return original_perform(*a, **kw)

        provider.inspect, provider.perform = inspect, perform
        summary, depth = lock_tick(store, provider, tracker=tracker)
        self.assertTrue(summary["ok"])
        self.assertEqual(depth, 0)
        self.assertTrue(seen)
        self.assertTrue(all(count > 0 for count in seen))
        self.assertEqual(store.data[URL1]["status"], "merged")

    def test_row_refresh_under_lock_honors_exclusion(self):
        store = FakeStore()
        provider = FakeProvider({URL1: make_state()})
        store.data[URL1] = {**new_row(URL1), "status": "active", "excluded": True}
        stale = {**new_row(URL1), "status": "active"}
        store.rows = lambda *, scope=None: [stale]
        summary, _ = lock_tick(store, provider)
        self.assertTrue(summary["ok"])
        self.assertEqual(provider.inspect_calls, [])
        self.assertEqual(provider.perform_calls, [])

    def test_auto_cancelled_guard_clears_pending(self):
        for change in ({"enabled": False}, {"target_branch": "release"}):
            with self.subTest(change=change):
                store = FakeStore()
                provider = FakeProvider({URL1: make_state()})

                def perform(action, url, config, snapshot, discussion_id=None, guard=None):
                    provider.perform_calls.append((action, url, copy.deepcopy(snapshot), discussion_id))
                    store.configure(**change)
                    self.assertIs(guard(), False)
                    raise TGitlabError("auto_cancelled", "cancelled",
                                       details={"mutation_attempted": False})

                provider.perform = perform
                s, _ = lock_tick(store, provider)
                if "target_branch" in change:
                    self.assertEqual((s["ok"], s["blocked"]), (False, "scope_changed"))
                else:
                    self.assertTrue(s["ok"] and any(e.get("reason") == "cancelled" for e in s["events"]))
                self.assertEqual((len(provider.perform_calls), store.data[URL1]["pending"], store.data[URL1]["status"] == "merged"), (1, None, False))


class StoreFindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "auto.sqlite3")
        self.store.configure(host="gitlab.example", project="group/app", target_branch="main",
                             user_id=7, enabled=True)

    def test_reconcile_never_deletes_or_marks_rows_with_pending(self):
        self.store.reconcile([URL1], 0)
        self.store.event(URL1, "merge_started", 1)
        self.store.update(URL1, pending=json.dumps({"action": "merge"}), absent_since=0)
        self.store.reconcile([], 10 ** 9)
        row = self.store.get(URL1)
        self.assertEqual(row["url"], URL1)
        self.assertIsNotNone(row["pending"])
        self.assertEqual(len(self.store.history(10)), 1)
        self.store.update(URL1, pending=None)
        self.store.reconcile([], 10 ** 9)
        self.assertEqual(self.store.get(URL1), {})
        self.assertEqual(self.store.history(10), [])

    def test_absent_pending_rebase_is_marked_absent_and_never_mutated(self):
        self.store.reconcile([URL1], 0)
        self.store.update(URL1, status="active", sha=SHA_A,
                          pending=json.dumps({"action": "rebase", "sha": SHA_A, "target_branch": "main"}))
        provider = FakeProvider({URL1: make_state(sha=SHA_A, need_rebase=False)})
        provider.discover = lambda cfg: []
        summary, _ = lock_tick(self.store, provider, now=10)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["discovered"], 0)
        self.assertEqual(provider.perform_calls, [])
        self.assertIsNotNone(self.store.get(URL1).get("absent_since"))

    def test_pending_merge_recovery_pauses_when_expected_sha_missing(self):
        self.store.reconcile([URL1], 0)
        self.store.update(URL1, status="active", sha=None,
                          pending=json.dumps({"action": "merge", "target_branch": "main"}))
        provider = FakeProvider({URL1: make_state(sha=SHA_A, merged=True, threads={})})
        provider.discover = lambda cfg: []
        summary, _ = lock_tick(self.store, provider, now=10)
        self.assertTrue(summary["ok"])
        self.assertEqual(provider.perform_calls, [])
        row = self.store.get(URL1)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["paused_reason"], "unexpected_change")
        self.assertIsNotNone(row["pending"])

    def test_incomplete_merged_readback_pauses_and_retains_pending(self):
        from t_gitlab import auto_provider_reads

        class _Client:
            def __init__(self):
                self.mr_gets = 0

            def paginate(self, host, path, params=None):
                return {"items": [], "completeness": {"comprehensive": True}}

            def get(self, host, path, params=None):
                if path == "/user":
                    return {"id": 7}
                if path == "/projects/group%2Fapp/merge_requests/1":
                    self.mr_gets += 1
                    if self.mr_gets == 1:
                        return {"iid": 1, "sha": SHA_A, "state": "opened", "target_branch": "main",
                                "author": {"id": 7}, "draft": False, "detailed_merge_status": "mergeable"}
                    return {"state": "merged"}
                if path.endswith("/discussions"):
                    return []
                if path.endswith("/approvals"):
                    return {"approved_by": [{"user": {"id": 99}}]}
                if path.endswith("/pipelines"):
                    return [{"id": 1, "sha": SHA_A, "status": "success"}]
                return {}

        snap = auto_provider_reads.inspect(
            _Client(), URL1, {"host": "gitlab.example", "project": "group/app", "target_branch": "main", "user_id": 7}
        )
        self.assertEqual(snap["sha"], "")
        self.assertEqual(snap["target_branch"], "")
        self.assertFalse(snap["merged"])
        self.store.reconcile([URL1], 0)
        self.store.update(URL1, status="active", sha=SHA_A,
                          pending=json.dumps({"action": "merge", "sha": SHA_A, "target_branch": "main"}))
        provider = FakeProvider({URL1: snap})
        provider.discover = lambda cfg: []
        summary, _ = lock_tick(self.store, provider, now=10)
        self.assertTrue(summary["ok"])
        row = self.store.get(URL1)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["paused_reason"], "unexpected_snapshot")
        self.assertIsNotNone(row["pending"])

    def test_unattempted_head_drift_pauses_and_clears_pending(self):
        self.store.reconcile([URL1], 0)
        provider = FakeProvider({URL1: make_state(sha=SHA_A, need_rebase=True, mergeable=False)})
        provider.perform = lambda *a, **kw: (_ for _ in ()).throw(
            TGitlabError("auto_head_drift", "drift", details={"mutation_attempted": False})
        )
        summary, _ = lock_tick(self.store, provider, now=10)
        self.assertTrue(summary["ok"])
        row = self.store.get(URL1)
        self.assertEqual((row["status"], row["paused_reason"], row["pending"]), ("paused", "unexpected_change", None))

    def test_store_scope_guards_every_scoped_operation(self):
        scope1 = self.store.scope()
        self.store.update(URL1, status="active")
        self.store.event(URL1, "observed", 10)
        self.store.configure(host="other.example")
        scope2 = self.store.scope()
        self.assertNotEqual(scope1, scope2)
        ops = (
            lambda: self.store.get(URL1, scope=scope1),
            lambda: self.store.rows(scope=scope1),
            lambda: self.store.history(10, scope=scope1),
            lambda: self.store.update(URL1, status="changed", scope=scope1),
            lambda: self.store.event(URL1, "changed", 20, scope=scope1),
            lambda: self.store.reconcile([URL1], 30, scope=scope1),
        )
        for op in ops:
            with self.assertRaises(ScopeChanged):
                op()
        self.assertEqual(self.store.rows(scope=scope2), [])
        self.assertEqual(self.store.history(10, scope=scope2), [])
        self.store.configure(host="gitlab.example")
        self.assertEqual(self.store.get(URL1)["status"], "active")
        self.assertEqual([e["kind"] for e in self.store.history(10)], ["observed"])


class RuntimeFindingTests(unittest.TestCase):
    def test_exclude_acquires_manual_mr_lock_or_blocks(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "auto.sqlite3"
        params = {"store_path": str(db), "host": "gitlab.example", "project": "group/app",
                  "target_branch": "main", "mode": "lenovo", "url": URL1}
        calls = []

        @contextmanager
        def blocked(url, manual=False):
            calls.append((url, manual))
            yield False

        with mock.patch.object(auto_runtime, "mr_lock", blocked):
            payload, code = auto_runtime.control("exclude", params)
        self.assertEqual((code, payload["ok"], payload["error"]["code"]),
                         (EXIT_BLOCKED, False, "mr_lock_unavailable"))
        self.assertEqual(calls, [(URL1, True)])
        self.assertIsNot(Store(db).get(URL1).get("excluded"), True)

        @contextmanager
        def granted(url, manual=False):
            calls.append((url, manual))
            yield True

        with mock.patch.object(auto_runtime, "mr_lock", granted):
            payload, code = auto_runtime.control("exclude", params)
        self.assertEqual(code, 0)
        self.assertTrue(payload["excluded"])
        self.assertTrue(Store(db).get(URL1)["excluded"])
        self.assertEqual(calls[-1], (URL1, True))


if __name__ == "__main__":
    unittest.main()
