"""Offline regression tests for bounded auto list reads."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import auto_engine, auto_runtime
from t_gitlab.auto_store import ScopeChanged, Store
from t_gitlab.models import EXIT_BLOCKED, EXIT_OK


def seed(store, size):
    scope = store.scope()
    with store._transaction(write=True) as conn:
        conn.execute("INSERT INTO auto_rows VALUES ('foreign', '0', '{}')")
        for i in reversed(range(size)):
            data = json.dumps({"url": "wrong", "excluded": i % 3 == 0,
                               "absent": i % 3 == 1, "status": "paused"})
            conn.execute("INSERT INTO auto_rows VALUES (?, ?, ?)",
                         (scope, str(i), data if i else "{"))


class AutoListTests(unittest.TestCase):
    def test_prefix_matches_full_read(self):
        for size in (0, 99, 100, 101, 1001):
            with self.subTest(size=size):
                store = Store(":memory:")
                seed(store, size)
                expected = auto_runtime._list({}, SimpleNamespace(rows=store.rows))
                sql = []
                store._memory_conn.set_trace_callback(sql.append)
                with patch.object(store, "_decode_row", wraps=store._decode_row) as decode:
                    result = auto_runtime._list({}, store)
                self.assertEqual(result, expected)
                self.assertEqual(decode.call_count, min(size, 100))
                self.assertTrue(any("ORDER BY url LIMIT 101" in q for q in sql))
                counts = [q for q in sql if q.startswith("SELECT COUNT")]
                self.assertEqual(len(counts), int(size > 100))
                self.assertEqual(sum(q.startswith("SELECT") for q in sql), 2 + int(size > 100))
                payload, code = result
                self.assertEqual(code, EXIT_OK)
                self.assertEqual(payload["count"], size)
                self.assertEqual(payload["returned"], min(size, 100))
                self.assertEqual(payload["omitted"], max(size - 100, 0))
                self.assertEqual(payload["truncated"], size > 100)

    def test_stale_scope_rolls_back(self):
        store = Store(":memory:")
        with self.assertRaises(ScopeChanged):
            store.list_rows(scope="stale")
        self.assertEqual(store.list_rows(), ([], 0))

    def test_writer_between_prefix_and_count(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.db")
            seed(store, 101)
            scope = store.scope()
            original = store._new_conn

            def insert(sql):
                if sql.startswith("SELECT COUNT"):
                    with store._transaction(write=True) as writer:
                        writer.execute("INSERT INTO auto_rows VALUES (?, '-1', '{}')", (scope,))

            def traced():
                conn = original()
                conn.set_trace_callback(insert)
                return conn

            with patch.object(store, "_new_conn", traced):
                rows, total = store.list_rows()
            self.assertEqual(total, 101)
            self.assertEqual(len(rows), 100)
            self.assertEqual(rows[0]["url"], "0")
            self.assertEqual(len(store.rows()), 102)

    def test_sql_failure_blocks_without_full_read(self):
        store = Store(":memory:")
        seed(store, 101)
        store._memory_conn.set_authorizer(
            lambda action, *args: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_FUNCTION
            else sqlite3.SQLITE_OK
        )
        with patch.object(auto_runtime, "_require_lenovo"), patch.object(
            auto_runtime, "_open_store", return_value=store
        ), patch.object(store, "rows") as full:
            payload, code = auto_runtime.control("list", {})
        full.assert_not_called()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertEqual(payload["error"]["code"], "auto_runtime_error")

    def test_engine_visits_row_beyond_list_cap(self):
        store = Store(":memory:")
        store.configure(enabled=True, observe_only=False)
        urls = [f"https://gitlab.example/a/b/-/merge_requests/{i:03}" for i in range(1, 102)]
        provider = Mock()
        provider.discover.return_value = urls
        with patch.object(auto_engine._Tick, "row") as visit:
            auto_engine.tick(store, provider, 123)
        self.assertEqual([call.args[0]["url"] for call in visit.call_args_list], urls)
