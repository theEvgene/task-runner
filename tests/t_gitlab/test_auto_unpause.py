"""Offline regression tests for the manual unpause transaction."""

import sqlite3
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import auto_runtime
from t_gitlab.auto_store import PauseResetRefused, ScopeChanged, Store
from t_gitlab.models import TGitlabError

URL = "https://gitlab.example/group/app/-/merge_requests/1"


class UnpauseTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.store.reconcile([URL], 1)
        self.store.update(URL, status="paused", paused_reason="unexpected_state")
        self.lock = self.enterContext(mock.patch.object(auto_runtime, "mr_lock", return_value=nullcontext(True)))

    def run_reset(self):
        return auto_runtime._unpause({"url": URL, "now": 2}, self.store)

    def test_receipt_uses_only_the_row_read_in_the_write_transaction(self):
        reset = self.store.reset_paused_with_reason
        statements = []

        def change_before_write(*args, **kwargs):
            self.store.update(URL, paused_reason="unexpected_change")
            self.store._memory_conn.set_trace_callback(statements.append)
            return reset(*args, **kwargs)

        with mock.patch.object(self.store, "get", side_effect=AssertionError), mock.patch.object(
            self.store, "reset_paused_with_reason", change_before_write
        ):
            payload, _ = self.run_reset()
        self.assertEqual(payload["previous_reason"], "unexpected_change")
        self.assertEqual(sum("SELECT data FROM auto_rows" in sql for sql in statements), 1)
        self.assertEqual([e["kind"] for e in self.store.history()].count("unpaused"), 1)

    def test_dict_api_and_custom_guards(self):
        for reset in (self.store.reset_paused, self.store.unpause):
            self.store.update(URL, status="paused", paused_reason="custom")
            with self.assertRaises(ScopeChanged):
                reset(URL, 2, expected_profile="stale", allowed_reasons={"custom"})
            with self.assertRaises(ScopeChanged):
                reset(URL, 2, scope="stale", allowed_reasons={"custom"})
            with self.assertRaises(PauseResetRefused):
                reset(URL, 2)
            self.assertEqual(reset(URL, 2, allowed_reasons={"custom"}), self.store.get(URL))

    def test_history_failure_rolls_back(self):
        before = self.store.get(URL), self.store.history()
        with mock.patch.object(self.store, "_append_history", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_reset()
        self.assertEqual((self.store.get(URL), self.store.history()), before)

    def test_refusals_leave_history_and_row_intact(self):
        history = self.store.history()
        for url, status, code in ((URL + "2", "paused", "mr_not_tracked"),
                                  (URL, "new", "mr_not_paused"),
                                  (URL, "paused", "pause_reason_not_resettable")):
            self.store.update(URL, status=status, paused_reason="custom")
            before = self.store.get(URL)
            with self.assertRaises(PauseResetRefused) as exc:
                self.store.reset_paused(url, 2)
            self.assertEqual(exc.exception.code, code)
            self.assertEqual((self.store.get(URL), self.store.history()), (before, history))

    def test_lock_and_scope_refusals(self):
        before = self.store.get(URL), self.store.history()
        self.lock.return_value = nullcontext(False)
        with self.assertRaises(TGitlabError) as exc:
            self.run_reset()
        self.assertEqual(exc.exception.code, "mr_lock_unavailable")
        self.lock.assert_called_once_with(URL, manual=True)
        self.lock.return_value = nullcontext(True)
        with mock.patch.object(self.store, "scope", return_value="stale"):
            with self.assertRaises(TGitlabError) as exc:
                self.run_reset()
        self.assertEqual(exc.exception.code, "scope_changed")
        self.assertEqual((self.store.get(URL), self.store.history()), before)
