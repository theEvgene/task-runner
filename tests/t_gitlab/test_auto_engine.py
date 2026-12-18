"""Offline contract tests for the durable auto-merge engine tick."""

import copy
import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import auto_engine

URL1 = "https://gitlab.example/group/app/-/merge_requests/1"
URL2 = "https://gitlab.example/group/app/-/merge_requests/2"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


class IncompleteDiscovery(Exception):
    pass


def new_row(url):
    return {"url": url, "excluded": False, "status": "", "absent_since": None, "sha": None, "pending": None}


class FakeStore:
    def __init__(self, **config):
        self.config_data = {
            "host": "gitlab.example", "project": "group/app", "target_branch": "main",
            "observe_only": False, "resolve_discussions": False, "enabled": True, "user_id": 7,
        }
        self.config_data.update(config)
        self.data = {}
        self.reconcile_calls = []
        self.update_calls = []
        self.events = []

    def scope(self): return (self.config_data["host"], self.config_data["project"])
    def config(self): return dict(self.config_data)
    def configure(self, **updates): self.config_data.update(updates)

    def reconcile(self, urls, now, **kw):
        self.reconcile_calls.append((list(urls), now))
        for url in urls:
            self.data.setdefault(url, new_row(url))["absent_since"] = None

    def get(self, url, **kw): return copy.deepcopy(self.data.get(url, {}))

    def update(self, url, **kw):
        kw.pop("scope", None)
        row = self.data.setdefault(url, new_row(url))
        row.update(copy.deepcopy(kw))
        self.update_calls.append((url, copy.deepcopy(kw)))
        return copy.deepcopy(row)

    def rows(self, **kw): return [copy.deepcopy(row) for row in self.data.values()]
    def history(self, limit=50, **kw): return []
    def event(self, url, kind, now, **kw): self.events.append((url, kind, now))


def make_state(**overrides):
    state = {
        "sha": SHA_A,
        "target_branch": "main",
        "eligible": True,
        "approved": True,
        "threads": {},
        "all_threads": {},
        "need_rebase": False,
        "ci_passed": True,
        "mergeable": True,
        "merged": False,
    }
    state.update(overrides)
    return state


class FakeProvider:
    def __init__(self, states):
        self.states = copy.deepcopy(states)
        self.discover_calls = 0
        self.inspect_calls = []
        self.perform_calls = []
        self.incomplete = False
        self.raise_before = set()
        self.apply_then_raise = set()
        self.on_perform = None
        self.on_rebase = None
        self.inspect_error = False

    def discover(self, config):
        self.discover_calls += 1
        if self.incomplete: raise IncompleteDiscovery("pagination incomplete")
        return list(self.states)

    def inspect(self, url, config):
        self.inspect_calls.append(url)
        if self.inspect_error: raise RuntimeError("read failed")
        state = copy.deepcopy(self.states[url])
        state.setdefault("all_threads", dict(state.get("threads") or {}))
        return state

    def _apply(self, action, url, discussion_id):
        state = self.states[url]
        if action == "rebase":
            state["need_rebase"] = False
            state["sha"] = SHA_C
            if self.on_rebase: self.on_rebase(state)
        elif action == "resolve":
            digest = state["threads"].pop(discussion_id, None)
            if digest is not None: state.setdefault("all_threads", {})[discussion_id] = digest
        elif action == "merge":
            state["merged"] = True

    def perform(self, action, url, config, snapshot, discussion_id=None, guard=None):
        self.perform_calls.append((action, url, copy.deepcopy(snapshot), discussion_id))
        if guard and guard() is False: raise RuntimeError("cancelled")
        if self.on_perform: self.on_perform(action, url, discussion_id)
        if action in self.raise_before: raise RuntimeError("transport uncertain")
        if action in self.apply_then_raise:
            self._apply(action, url, discussion_id); raise RuntimeError("ack lost")
        self._apply(action, url, discussion_id)
        return True


class BaseEngineTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.provider = FakeProvider({URL1: make_state()})
        self.lock_calls = []
        self.blocked = set()

    def tick(self, now=1000):
        @contextmanager
        def fake_lock(url, manual=False):
            self.lock_calls.append((url, manual)); yield url not in self.blocked

        with patch.object(auto_engine, "_mr_lock", fake_lock):
            return auto_engine.tick(self.store, self.provider, now)

    def actions(self): return [(call[0], call[1], call[3]) for call in self.provider.perform_calls]


class DisabledObserveDiscoveryTests(BaseEngineTest):
    def test_disabled_does_no_reads_writes_or_reconcile(self):
        self.store.configure(enabled=False)
        summary = self.tick()
        self.assertFalse(summary["enabled"])
        self.assertEqual(self.provider.discover_calls, 0)
        self.assertEqual(self.provider.inspect_calls, [])
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.reconcile_calls, [])
        self.assertEqual(self.store.update_calls, [])

    def test_observe_only_has_no_mutations_even_with_pending(self):
        self.store.configure(observe_only=True)
        self.store.data[URL1] = {
            "url": URL1,
            "excluded": False,
            "status": "active",
            "absent_since": None,
            "sha": SHA_A,
            "pending": "merge",
        }
        summary = self.tick()
        self.assertTrue(summary["observe_only"])
        self.assertEqual(self.provider.inspect_calls, [URL1])
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.reconcile_calls, [])
        self.assertEqual(self.store.update_calls, [])
        self.assertEqual(self.store.events, [])
        self.assertEqual(self.store.data[URL1]["pending"], "merge")
        self.assertFalse(self.lock_calls)

    def test_incomplete_discovery_never_reconciles_or_mutates(self):
        self.provider.states[URL2] = make_state(approved=False)
        self.tick(1000)
        self.assertEqual(len(self.store.reconcile_calls), 1)
        self.store.update_calls.clear()
        self.provider.perform_calls.clear()
        self.provider.incomplete = True
        summary = self.tick(1300)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["blocked"], "incomplete_discovery")
        self.assertEqual(len(self.store.reconcile_calls), 1)
        self.assertEqual(self.store.update_calls, [])
        self.assertEqual(self.provider.perform_calls, [])
        self.assertIn(URL1, self.store.data)
        self.assertIn(URL2, self.store.data)

    def test_invalid_discovery_shape_is_incomplete(self):
        self.provider.discover = lambda config: [URL1, 5]
        summary = self.tick()
        self.assertEqual(summary["blocked"], "incomplete_discovery")
        self.assertEqual(self.store.reconcile_calls, [])
        self.assertEqual(self.provider.perform_calls, [])


class GuardPriorityTests(BaseEngineTest):
    def test_excluded_row_skipped_before_inspect_and_writes(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.store.data[URL1] = {
            "url": URL1,
            "excluded": True,
            "status": "active",
            "absent_since": None,
            "sha": SHA_A,
            "pending": None,
        }
        self.tick()
        self.assertEqual(self.provider.inspect_calls, [])
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.lock_calls, [])

    def test_manual_lock_priority_stops_write_until_released(self):
        self.blocked.add(URL1)
        self.tick(1000)
        self.assertEqual(self.lock_calls, [(URL1, False)])
        self.assertEqual(self.provider.perform_calls, [])
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.blocked.clear()
        self.tick(1300)
        self.assertEqual(self.actions(), [("merge", URL1, None)])
        self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_enabled_rechecked_before_each_opt_in_resolve(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1", "t2": "d2"}

        def disable_after_first(action, url, discussion_id):
            if action == "resolve" and discussion_id == "t1":
                self.store.configure(enabled=False)

        self.provider.on_perform = disable_after_first
        self.tick(1000)
        self.assertEqual(self.actions(), [("resolve", URL1, "t1")])
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")
        self.provider.on_perform = None
        self.store.configure(enabled=True)
        self.tick(1300)
        self.assertEqual(
            self.actions(),
            [("resolve", URL1, "t1"), ("resolve", URL1, "t2"), ("merge", URL1, None)],
        )

    def test_excluded_rechecked_before_each_opt_in_resolve(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1", "t2": "d2"}

        def exclude_after_first(action, url, discussion_id):
            if action == "resolve" and discussion_id == "t1":
                self.store.data[URL1]["excluded"] = True

        self.provider.on_perform = exclude_after_first
        self.tick(1000)
        self.assertEqual(self.actions(), [("resolve", URL1, "t1")])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")

    def test_manual_lock_appearing_mid_flow_stops_next_write(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1", "t2": "d2"}

        def block_after_first(action, url, discussion_id):
            if action == "resolve" and discussion_id == "t1":
                self.blocked.add(URL1)

        self.provider.on_perform = block_after_first
        self.tick(1000)
        self.assertEqual(self.actions(), [("resolve", URL1, "t1")])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")
        self.provider.on_perform = None
        self.blocked.clear()
        self.tick(1300)
        self.assertEqual(
            self.actions(),
            [("resolve", URL1, "t1"), ("resolve", URL1, "t2"), ("merge", URL1, None)],
        )


class HappyPathTests(BaseEngineTest):
    def test_ready_mr_merges_once_and_is_not_duplicated(self):
        self.tick(1000)
        self.assertEqual(self.actions(), [("merge", URL1, None)])
        row = self.store.data[URL1]
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(row["sha"], SHA_A)
        self.provider.perform_calls.clear()
        self.provider.inspect_calls.clear()
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.provider.inspect_calls, [])

    def test_not_ready_waits_without_writes(self):
        for field in ("approved", "ci_passed", "mergeable", "eligible"):
            with self.subTest(field=field):
                self.setUp()
                self.provider.states[URL1][field] = False
                self.tick()
                self.assertEqual(self.provider.perform_calls, [])
                self.assertEqual(self.store.data[URL1]["status"], "active")
                self.assertIsNone(self.store.data[URL1]["pending"])

    def test_threads_waits_when_resolution_not_opted_in(self):
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.tick()
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.data[URL1]["status"], "active")

    def test_resolve_all_opt_in_then_merge(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t2": "d2", "t1": "d1"}
        self.tick(1000)
        self.assertEqual(
            self.actions(),
            [
                ("resolve", URL1, "t1"),
                ("resolve", URL1, "t2"),
                ("merge", URL1, None),
            ],
        )
        row = self.store.data[URL1]
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(json.loads(row["threads"]), {})


class RebaseTests(BaseEngineTest):
    def test_rebase_only_when_needed_then_revalidate_next_tick(self):
        self.provider.states[URL1]["need_rebase"] = True
        approved_after_rebase = {"value": False}

        def reset_approval(state):
            state["approved"] = approved_after_rebase["value"]

        self.provider.on_rebase = reset_approval
        self.tick(1000)
        self.assertEqual(self.actions(), [("rebase", URL1, None)])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.assertEqual(self.store.data[URL1]["sha"], SHA_C)
        self.provider.perform_calls.clear()
        # Next tick must revalidate approvals and wait, not merge stale state.
        self.tick(1300)
        self.assertEqual(self.actions(), [])
        self.assertEqual(self.store.data[URL1]["status"], "active")
        self.provider.states[URL1]["approved"] = True
        self.tick(1600)
        self.assertEqual(self.actions(), [("merge", URL1, None)])


class DriftAndPersistenceTests(BaseEngineTest):
    def test_target_drift_pauses_persistently(self):
        st = self.provider.states[URL1]
        st["approved"] = False; self.tick(700)
        st["approved"], st["target_branch"] = True, "release"; self.tick(1000)
        self.assertEqual((self.provider.perform_calls, self.store.data[URL1]["status"], self.store.data[URL1]["paused_reason"]), ([], "paused", "target_drift"))
        st["target_branch"] = "main"; self.tick(1300)
        self.assertEqual((self.provider.perform_calls, self.store.data[URL1]["status"]), ([], "paused"))

    def test_sha_drift_refreshes_once_then_requires_current_approval_ci_and_merges(self):
        self.provider.states[URL1]["approved"] = False
        self.tick(1000)
        self.assertEqual(self.store.data[URL1]["sha"], SHA_A)
        # New head SHA is already ready in the snapshot, but the drift tick
        # must only refresh the tracked SHA without merging or any other write.
        self.provider.states[URL1]["sha"] = SHA_B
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

    def test_thread_snapshot_change_across_cycles_pauses_persistently(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["eligible"] = False
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.tick(1000)
        self.provider.states[URL1]["eligible"] = True
        self.provider.states[URL1]["threads"] = {"t1": "d2"}
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.data[URL1]["status"], "paused")
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.tick(1600)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.data[URL1]["status"], "paused")

    def test_new_thread_across_cycles_pauses_persistently(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["eligible"] = False
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.tick(1000)
        self.provider.states[URL1]["eligible"] = True
        self.provider.states[URL1]["threads"]["t2"] = "d2"
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertEqual(self.store.data[URL1]["status"], "paused")


class PendingCrashReadbackTests(BaseEngineTest):
    def test_pending_merge_applied_is_reconciled_without_duplicate(self):
        self.provider.apply_then_raise.add("merge")
        self.tick(1000)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertIsNotNone(json.loads(self.store.data[URL1]["pending"])["action"])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")
        self.provider.apply_then_raise.clear()
        self.tick(1300)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertEqual(self.store.data[URL1]["status"], "merged")
        self.assertIsNone(self.store.data[URL1]["pending"])

    def test_pending_merge_not_applied_clears_without_retry_same_tick(self):
        self.provider.raise_before.add("merge")
        self.tick(1000)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertIsNotNone(self.store.data[URL1]["pending"])
        self.provider.raise_before.clear()
        self.tick(1300)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.assertNotEqual(self.store.data[URL1]["status"], "merged")
        self.tick(1600)
        self.assertEqual(len(self.provider.perform_calls), 2)
        self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_pending_rebase_applied_resolves_on_next_tick(self):
        self.provider.states[URL1]["need_rebase"] = True
        self.provider.apply_then_raise.add("rebase")
        self.tick(1000)
        self.assertEqual(self.actions(), [("rebase", URL1, None)])
        self.assertIsNotNone(self.store.data[URL1]["pending"])
        self.provider.apply_then_raise.clear()
        self.tick(1300)
        # Rebase readback applies new SHA and revalidates fresh before merge.
        self.assertEqual(
            self.actions(),
            [("rebase", URL1, None), ("merge", URL1, None)],
        )
        self.assertEqual(self.store.data[URL1]["status"], "merged")
        self.assertIsNone(self.store.data[URL1]["pending"])

    def test_pending_rebase_not_applied_does_not_duplicate(self):
        self.provider.states[URL1]["need_rebase"] = True
        self.provider.raise_before.add("rebase")
        self.tick(1000)
        self.assertEqual(self.actions(), [("rebase", URL1, None)])
        self.provider.raise_before.clear()
        self.provider.perform_calls.clear()
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.tick(1600)
        self.assertEqual(self.actions(), [("rebase", URL1, None)])

    def test_pending_resolve_applied_continues_remaining_then_merge(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1", "t2": "d2"}
        self.provider.apply_then_raise.add("resolve")
        self.tick(1000)
        self.assertEqual(self.actions(), [("resolve", URL1, "t1")])
        self.assertIsNotNone(self.store.data[URL1]["pending"])
        self.provider.apply_then_raise.clear()
        self.tick(1300)
        self.assertEqual(
            self.actions(),
            [
                ("resolve", URL1, "t1"),
                ("resolve", URL1, "t2"),
                ("merge", URL1, None),
            ],
        )
        self.assertEqual(self.store.data[URL1]["status"], "merged")

    def test_pending_resolve_not_applied_clears_without_duplicate_then_retries(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.provider.raise_before.add("resolve")
        self.tick(1000)
        self.assertEqual(self.actions(), [("resolve", URL1, "t1")])
        self.assertIsNotNone(self.store.data[URL1]["pending"])
        self.provider.raise_before.clear()
        self.provider.perform_calls.clear()
        self.tick(1300)
        self.assertEqual(self.provider.perform_calls, [])
        self.assertIsNone(self.store.data[URL1]["pending"])
        self.tick(1600)
        self.assertEqual(
            self.actions(),
            [("resolve", URL1, "t1"), ("merge", URL1, None)],
        )

    def test_unexpected_change_during_pending_pauses_and_keeps_marker(self):
        self.store.configure(resolve_discussions=True)
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.provider.raise_before.add("resolve")
        self.tick(1000)
        self.provider.raise_before.clear()
        self.provider.states[URL1]["threads"] = {"t1": "changed"}
        self.tick(1300)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertEqual(self.store.data[URL1]["status"], "paused")
        self.assertEqual(self.store.data[URL1]["paused_reason"], "unexpected_change")
        self.assertIsNotNone(self.store.data[URL1]["pending"])
        self.provider.states[URL1]["threads"] = {"t1": "d1"}
        self.tick(1600)
        self.assertEqual(len(self.provider.perform_calls), 1)
        self.assertEqual(self.store.data[URL1]["status"], "paused")

    def test_inspect_error_during_pending_keeps_marker(self):
        self.provider.raise_before.add("merge")
        self.tick(1000)
        self.provider.raise_before.clear()
        marker = self.store.data[URL1]["pending"]
        self.provider.inspect_error = True
        self.tick(1300)
        self.assertEqual(self.store.data[URL1]["pending"], marker)
        self.assertEqual(len(self.provider.perform_calls), 1)


if __name__ == "__main__":
    unittest.main()
