"""Regression tests for manual lock priority and transient snapshots."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import auto_engine, auto_lock
from t_gitlab.models import TGitlabError

URL1 = "https://gitlab.example/group/app/-/merge_requests/1"
SHA_A = "a" * 40


class FakeStore:
    def __init__(self):
        self.config_data = {
            "host": "gitlab.example", "project": "group/app", "target_branch": "main",
            "observe_only": False, "resolve_discussions": False, "enabled": True, "user_id": 7,
        }
        self.data = {}
        self.events = []

    def config(self): return dict(self.config_data)
    def get(self, url, **kw): return dict(self.data.get(url, {}))
    def rows(self, **kw): return [dict(row) for row in self.data.values()]
    def event(self, url, kind, now, **kw): self.events.append((url, kind, now))
    def reconcile(self, urls, now, **kw):
        for url in urls:
            self.data.setdefault(url, {
                "url": url, "excluded": False, "status": "", "absent_since": None,
                "sha": None, "pending": None,
            })["absent_since"] = None

    def update(self, url, **kw):
        kw.pop("scope", None)
        row = self.data.setdefault(url, {"url": url})
        row.update(kw)
        return dict(row)


class FakeProvider:
    def __init__(self):
        self.perform_calls = []
        self.on_perform = None

    def discover(self, cfg): return [URL1]

    def inspect(self, url, cfg):
        return {
            "sha": SHA_A, "target_branch": "main", "eligible": True, "approved": True,
            "threads": {}, "all_threads": {}, "need_rebase": False,
            "ci_passed": True, "mergeable": True, "merged": False,
        }

    def perform(self, action, url, cfg, snap, discussion_id=None, guard=None):
        self.perform_calls.append((action, url, guard))
        if self.on_perform:
            self.on_perform(self, action, url, guard)
        return True


class LockPriorityTests(unittest.TestCase):
    def test_reentrant_auto_lock_yields_false_while_manual_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}):
                self.assertFalse(auto_lock.manual_waiting(URL1))
                acquired = []
                errors = []
                started = threading.Event()

                def manual_request():
                    try:
                        started.set()
                        with auto_lock.mr_lock(URL1, manual=True) as ok:
                            acquired.append(ok)
                    except Exception as exc:
                        errors.append(exc)

                with auto_lock.mr_lock(URL1, manual=False) as outer:
                    self.assertTrue(outer)
                    thread = threading.Thread(target=manual_request)
                    thread.start()
                    deadline = time.monotonic() + 5
                    while not auto_lock.manual_waiting(URL1):
                        if time.monotonic() > deadline:
                            self.fail("manual request never began waiting")
                        time.sleep(0.01)
                    with auto_lock.mr_lock(URL1, manual=False) as inner:
                        self.assertFalse(inner)
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(acquired, [True])

    def test_guard_cancels_auto_write_when_manual_starts_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}):
                store, provider = FakeStore(), FakeProvider()
                manual_acquired = []
                manual_errors = []
                guard_results = []
                manual_threads = []

                def manual_request():
                    try:
                        with auto_lock.mr_lock(URL1, manual=True) as ok:
                            manual_acquired.append(ok)
                    except Exception as exc:
                        manual_errors.append(exc)

                def on_perform(_provider, _action, _url, guard):
                    thread = threading.Thread(target=manual_request)
                    manual_threads.append(thread)
                    thread.start()
                    deadline = time.monotonic() + 5
                    while not auto_lock.manual_waiting(URL1):
                        if time.monotonic() > deadline:
                            self.fail("manual request never began waiting")
                        time.sleep(0.01)
                    guard_results.append(guard())
                    raise TGitlabError(
                        "auto_cancelled", "cancelled before write",
                        details={"mutation_attempted": False},
                    )

                provider.on_perform = on_perform
                summary = auto_engine.tick(store, provider, 1000)
                self.assertTrue(summary["ok"])
                self.assertEqual(guard_results, [False])
                self.assertEqual(len(provider.perform_calls), 1)
                self.assertEqual(store.data[URL1]["status"], "active")
                self.assertIsNone(store.data[URL1]["pending"])
                manual_threads[0].join(timeout=10)
                self.assertFalse(manual_threads[0].is_alive())
                self.assertEqual(manual_errors, [])
                self.assertEqual(manual_acquired, [True])
                self.assertFalse(auto_lock.manual_waiting(URL1))
                provider.on_perform = None
                auto_engine.tick(store, provider, 1300)
                self.assertEqual(len(provider.perform_calls), 2)
                self.assertEqual(store.data[URL1]["status"], "merged")

    def test_transient_snapshot_waits_without_pausing_or_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}):
                store, provider = FakeStore(), FakeProvider()
                valid_inspect = provider.inspect
                transient = {
                    "sha": "", "target_branch": "", "eligible": False, "approved": False,
                    "threads": {}, "all_threads": {}, "need_rebase": False,
                    "ci_passed": False, "mergeable": False, "merged": False,
                    "transient": True,
                }
                provider.inspect = lambda url, cfg: transient
                store.data[URL1] = {
                    "url": URL1, "excluded": False, "status": "active",
                    "absent_since": None, "sha": None, "pending": None,
                }
                summary = auto_engine.tick(store, provider, 1000)
                self.assertTrue(summary["ok"])
                self.assertEqual(provider.perform_calls, [])
                self.assertEqual(store.data[URL1]["status"], "active")
                self.assertIsNone(store.data[URL1]["pending"])
                self.assertTrue(any(
                    ev["event"] == "waiting" and ev.get("reason") == "transient_snapshot"
                    for ev in summary["events"]
                ))
                provider.inspect = valid_inspect
                auto_engine.tick(store, provider, 1300)
                self.assertEqual(len(provider.perform_calls), 1)
                self.assertEqual(store.data[URL1]["status"], "merged")

    def test_transient_snapshot_with_pending_still_pauses_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}):
                store, provider = FakeStore(), FakeProvider()
                store.data[URL1] = {
                    "url": URL1, "excluded": False, "status": "active",
                    "absent_since": None, "sha": SHA_A,
                    "pending": '{"action":"merge","at":900,"sha":"' + SHA_A + '","threads":{}}',
                }
                provider.inspect = lambda url, cfg: {
                    "sha": "", "target_branch": "", "eligible": False, "approved": False,
                    "threads": {}, "all_threads": {}, "need_rebase": False,
                    "ci_passed": False, "mergeable": False, "merged": False,
                    "transient": True,
                }
                auto_engine.tick(store, provider, 1000)
                self.assertEqual(provider.perform_calls, [])
                self.assertEqual(store.data[URL1]["status"], "paused")
                self.assertEqual(store.data[URL1]["paused_reason"], "unexpected_snapshot")


if __name__ == "__main__":
    unittest.main()
