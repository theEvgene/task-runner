"""Transaction-local config reads and guards for auto-merge storage."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_gitlab.auto_feedback import profile_fingerprint
from t_gitlab.auto_store import CONFIG_DEFAULTS, ScopeChanged, Store


class ConfigTransactionTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.conn = self.store._memory_conn
        self.addCleanup(self.conn.close)
        self.cfg = self.store.configure(project="a", enabled=True, extra="keep")
        self.scope = self.store.scope()
        self.profile = profile_fingerprint(self.cfg)
        self.sql = []
        self.conn.set_trace_callback(self.sql.append)

    def reads(self):
        return sum(q.lower().startswith("select") and "auto_config" in q.lower() for q in self.sql)

    def test_one_read_per_call_and_scope_switch_with_old_guards(self):
        for required in (True, False):
            self.sql.clear()
            self.store.update("u", require_enabled=required, sha="old")
            self.assertEqual(self.reads(), 1)
        self.sql.clear()
        cfg, row = self.store.config_and_row("u", scope=self.scope, expected_profile=self.profile)
        self.assertEqual((cfg, row["sha"]), (self.cfg, "old"))
        self.assertEqual(self.reads(), 1)
        self.sql.clear()
        new = self.store.configure(expected_scope=self.scope, expected_profile=self.profile, project="b")
        self.assertEqual(self.reads(), 1)
        self.assertEqual(new, {**self.cfg, "project": "b"})
        self.assertEqual(self.store.config_and_row("u"), (new, {}))

    def test_guards_precede_coercion_and_row_access(self):
        self.store.configure(target_branch="changed", enabled=False)
        changes = self.conn.total_changes
        for scope, reason in [("stale", "scope changed"), (self.scope, "profile changed")]:
            with self.assertRaisesRegex(ScopeChanged, reason):
                self.store.configure(expected_scope=scope, expected_profile=self.profile, user_id="invalid")
            with self.assertRaisesRegex(ScopeChanged, reason):
                self.store.config_and_row("u", scope=scope, expected_profile=self.profile)
            with self.assertRaisesRegex(ScopeChanged, reason):
                self.store.update("u", scope=scope, expected_profile=self.profile, require_enabled=True)
        self.assertEqual(self.conn.total_changes, changes)
        self.assertFalse(any("auto_rows" in q for q in self.sql))

    def test_enabled_requires_boolean_true(self):
        for raw in ('{"enabled":false}', '{"enabled":1}'):
            self.conn.execute("UPDATE auto_config SET data = ?", (raw,))
            changes = self.conn.total_changes
            with self.assertRaisesRegex(ScopeChanged, "disabled before SHA refresh"):
                self.store.update("u", require_enabled=True)
            self.assertEqual(self.conn.total_changes, changes)
        self.assertFalse(any("auto_rows" in q for q in self.sql))

    def test_malformed_config_and_serialization_rollback(self):
        for raw in ("{", "[]"):
            self.conn.execute("UPDATE auto_config SET data = ?", (raw,))
            self.assertEqual(self.store.config_and_row("u"), (CONFIG_DEFAULTS, {}))
        changes = self.conn.total_changes
        with self.assertRaises(TypeError):
            self.store.configure(project="bad", extra=object())
        with self.assertRaises(TypeError):
            self.store.update("u", extra=object())
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(self.store.config_and_row("u"), (CONFIG_DEFAULTS, {}))

    def test_busy_retry_revalidates_after_rollback(self):
        def disable(delay):
            self.assertFalse(self.conn.in_transaction)
            self.conn.execute("UPDATE auto_config SET data = ?", ('{"enabled":false}',))

        with mock.patch.object(self.store, "_encode_row", side_effect=sqlite3.OperationalError("busy")), \
                mock.patch("t_gitlab.auto_store.time.sleep", side_effect=disable) as sleep:
            with self.assertRaisesRegex(ScopeChanged, "disabled before SHA refresh"):
                self.store.update("u", require_enabled=True, sha="new")
        sleep.assert_called_once()
        self.assertEqual(self.reads(), 2)
        self.assertEqual(self.store.rows(), [])

    def test_wal_read_uses_original_snapshot_then_refreshes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "store.db"
            reader, writer = Store(path), Store(path)
            old = writer.configure(project="a")
            row = writer.update("u", sha="old")
            load = reader._config_row

            def switch(conn):
                cfg = load(conn)
                writer.update("u", sha="changed")
                writer.configure(project="b")
                writer.update("u", sha="new")
                return cfg

            with mock.patch.object(reader, "_config_row", side_effect=switch):
                self.assertEqual(reader.config_and_row("u"), (old, row))
            cfg, row = reader.config_and_row("u")
            self.assertEqual((cfg["project"], row["sha"]), ("b", "new"))
