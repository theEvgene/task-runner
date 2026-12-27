"""Offline regression tests for runtime feedback identities."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import auto_runtime as runtime
from t_gitlab.auto_store import Store


class TickGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "store.db"
        self.store = Store(self.path)
        self.enterContext(patch.object(runtime, "Provider", object))
        self.enterContext(patch.object(runtime, "_open_store", return_value=self.store))
        self.tick = self.enterContext(patch.object(runtime, "tick"))
        self.record = self.enterContext(patch.object(runtime.auto_feedback, "record_tick"))
        self.failure = self.enterContext(patch.object(runtime.auto_feedback, "record_failure"))
        self.entries = (lambda: runtime._sync({"now": 1}, self.store),
                        lambda: runtime.tick_once(self.path, 1))

    def test_one_config_row_for_both_failure_guards(self):
        scope = self.store.scope()
        profile = runtime.auto_feedback.profile_fingerprint(self.store.config())
        error = RuntimeError("offline")
        self.tick.side_effect = error
        for entry in self.entries:
            with patch.object(self.store, "_config_row", wraps=self.store._config_row) as read:
                with self.assertRaises(RuntimeError):
                    entry()
                read.assert_called_once()
            self.failure.assert_called_once_with(self.store, error, now=1,
                                                  expected_scope=scope, expected_profile=profile)
            self.failure.reset_mock()

    def test_engine_identities_win_and_scope_change_suppresses_feedback(self):
        for entry in self.entries:
            result = {"scope": "new", "profile": "updated"}
            self.tick.return_value = result
            entry()
            self.record.assert_called_once_with(self.store, result, now=1,
                                                 expected_scope="new", expected_profile="updated")
            self.record.reset_mock()
            self.tick.return_value = {"blocked": "scope_changed"}
            entry()
            self.record.assert_not_called()

    def test_custom_scope_and_optional_accessors(self):
        profile = runtime.auto_feedback.profile_fingerprint({})
        for methods in ([], ["scope"], ["config"], ["scope", "config"]):
            store = Mock(spec=methods)
            if "scope" in methods:
                store.scope.return_value = "external"
            if "config" in methods:
                store.config.return_value = {}
            self.assertEqual(runtime._tick_guards(store),
                             ("external" if "scope" in methods else None,
                              profile if "config" in methods else None))
            self.assertEqual([call[0] for call in store.method_calls], methods)

        class CustomStore(Store):
            def scope(self):
                return "override"

        self.assertEqual(runtime._tick_guards(CustomStore(self.path))[0], "override")
