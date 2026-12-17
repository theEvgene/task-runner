"""Storage and manual MR lock tests for the auto-merge worker."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.auto_lock import mr_lock  # noqa: E402
from t_gitlab.auto_store import ABSENT_TTL_SECONDS, Store  # noqa: E402

URL1 = "https://gitlab.example.com/group/app/-/merge_requests/1"
URL2 = "https://gitlab.example.com/group/app/-/merge_requests/2"


class AutoStoreTests(unittest.TestCase):
    def test_config_reconcile_absence_reset_and_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "nested" / "user" / "auto.sqlite3"
            store = Store(db)
            self.assertTrue(db.is_file())
            self.assertFalse(store.config()["enabled"])
            updated = store.configure(
                enabled=True, host="gitlab.example.com", project="group/app",
                target_branch="main", observe_only=True, resolve_discussions=False, user_id=7,
            )
            self.assertEqual(updated["user_id"], 7)
            self.assertTrue(updated["observe_only"])
            self.assertEqual(Store(db).config()["project"], "group/app")

            self.assertEqual(store.get(URL1), {})
            store.reconcile([URL1, URL2], 1000)
            self.assertEqual({r["url"] for r in store.rows()}, {URL1, URL2})
            row = store.get(URL1)
            for field in ("url", "excluded", "status", "absent_since", "sha", "pending"):
                self.assertIn(field, row)
            self.assertIsNone(row["absent_since"])

            store.reconcile([URL1], 2000)
            self.assertEqual(store.get(URL2)["absent_since"], 2000)
            store.reconcile([URL1], 5000)
            self.assertEqual(store.get(URL2)["absent_since"], 2000)
            store.reconcile([URL1, URL2], 6000)
            self.assertIsNone(store.get(URL2)["absent_since"])

            store.reconcile([URL2], 7000)
            self.assertEqual(store.get(URL1)["absent_since"], 7000)
            store.event(URL1, "merge", 7000)
            store.reconcile([URL2], 7000 + 604799)
            self.assertTrue(store.get(URL1))
            self.assertEqual(len(store.history()), 1)
            store.reconcile([URL2], 7000 + 604800)
            self.assertEqual(store.get(URL1), {})
            self.assertEqual(store.history(), [])
            self.assertTrue(store.get(URL2))

    def test_update_merge_upsert_history_bounds_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.update(URL1, status="ready", sha="abc", pending={"actions": ["merge"]})
            self.assertEqual(store.get(URL1)["sha"], "abc")
            self.assertEqual(store.get(URL1)["pending"], {"actions": ["merge"]})
            store.update(URL1, excluded=True)
            row = store.get(URL1)
            self.assertEqual(row["sha"], "abc")
            self.assertTrue(row["excluded"])

            store.event(URL1, "first", 10)
            store.event(URL1, "second", 11)
            self.assertEqual([e["kind"] for e in store.history()], ["second", "first"])
            self.assertEqual(store.history()[0]["at"], 11)
            self.assertEqual(store.history()[0]["ts"], 11)
            for index in range(260):
                store.event(URL1, f"e{index}", 100 + index)
            bounded = store.history(limit=1000)
            self.assertEqual(len(bounded), 200)
            self.assertEqual(bounded[0]["kind"], "e259")
            self.assertEqual(len(store.history()), 50)

            barrier = threading.Barrier(8)
            errors: list[BaseException] = []

            def worker(index: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    store.update(URL2, **{f"field_{index}": index})
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(errors, [])
            final = store.get(URL2)
            for index in range(8):
                self.assertEqual(final[f"field_{index}"], index)

    def test_scope_isolation_reopen_restore_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "auto.sqlite3"
            store = Store(db)
            base = dict(host="gitlab.example.com", project="group/app",
                        target_branch="main", user_id=7)
            store.configure(**base)
            store.reconcile([URL1, URL2], 1000)
            store.update(URL1, status="active", sha="abc")
            store.event(URL1, "merged", 1000)

            # Switching project hides old rows/history without marking them absent.
            store.configure(project="group/other")
            self.assertEqual((store.rows(), store.history(), store.get(URL1)), ([], [], {}))
            store.reconcile([URL2], 2000)
            self.assertEqual({r["url"] for r in store.rows()}, {URL2})
            self.assertEqual(store.history(), [])

            # Same project under another account or host is an isolated scope.
            store.configure(project="group/app", user_id=8)
            self.assertEqual((store.rows(), store.history()), ([], []))
            store.event(URL1, "other-account", 1500)
            store.configure(host="gitlab.other.example", user_id=7)
            self.assertEqual((store.rows(), store.history()), ([], []))

            # Reopening under the original scope restores its records untouched.
            store.configure(**base)
            reopened = Store(db)
            self.assertEqual({r["url"] for r in reopened.rows()}, {URL1, URL2})
            self.assertEqual((reopened.get(URL1)["sha"], reopened.get(URL1)["absent_since"]),
                             ("abc", None))
            self.assertEqual([e["kind"] for e in reopened.history()], ["merged"])
            reopened.event(URL2, "app-url2", 2100)

            # TTL deletion in one scope never purges rows/history of another scope,
            # including history recorded for the very same URL.
            reopened.configure(project="group/other")
            reopened.event(URL2, "other-history", 2500)
            reopened.reconcile([], 3000)
            self.assertEqual(reopened.get(URL2)["absent_since"], 3000)
            renewed = Store(db)
            renewed.configure(project="group/other")
            self.assertEqual([e["kind"] for e in renewed.history()], ["other-history"])
            renewed.reconcile([], 3000 + ABSENT_TTL_SECONDS)
            self.assertEqual((renewed.rows(), renewed.history()), ([], []))
            reopened.configure(project="group/app", user_id=7)
            self.assertEqual({r["url"] for r in reopened.rows()}, {URL1, URL2})
            self.assertEqual([e["kind"] for e in reopened.history()], ["app-url2", "merged"])
            reopened.configure(user_id=8)
            self.assertEqual([e["kind"] for e in reopened.history()], ["other-account"])

    def test_reconcile_rejects_malformed_input_without_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.reconcile([URL1], 1000)
            store.event(URL1, "merge", 1000)
            bad_inputs = [
                None, "url", b"url", {"url": URL1}, 123,
                [URL1, None], [123], [""], iter([URL2, object()]),
            ]
            for bad in bad_inputs:
                with self.subTest(bad=bad):
                    with self.assertRaises((TypeError, ValueError)):
                        store.reconcile(bad, 1000 + ABSENT_TTL_SECONDS * 2)
                    self.assertEqual([r["url"] for r in store.rows()], [URL1])
                    self.assertIsNone(store.get(URL1)["absent_since"])
                    self.assertEqual([e["kind"] for e in store.history()], ["merge"])
            # A genuinely empty list is still a valid complete discovery result.
            store.reconcile([], 1000)
            self.assertEqual(store.get(URL1)["absent_since"], 1000)


class AutoLockTests(unittest.TestCase):
    def test_local_mr_write_dispatch_uses_manual_lock_only_for_real_writes(self) -> None:
        from contextlib import contextmanager
        from t_gitlab import cli_exec

        calls: list[tuple[str, bool]] = []

        @contextmanager
        def fake_lock(url: str, manual: bool = False):
            calls.append((url, manual))
            yield True

        sentinel = ({"ok": True}, 0)
        with mock.patch.object(cli_exec, "mr_lock", fake_lock), mock.patch.object(
            cli_exec, "_mutate_unlocked", return_value=sentinel
        ) as inner:
            self.assertEqual(
                cli_exec._mutate("set-draft", {"url": URL1, "draft": False}, object(), "op", {}, plan_only=False),
                sentinel,
            )
            cli_exec._mutate("set-draft", {"url": URL1, "draft": False}, object(), "op", {}, plan_only=True)
            cli_exec._mutate("create-mr", {"host": "h", "project": "p"}, object(), "op", {}, plan_only=False)
        self.assertEqual(calls, [(URL1, True)])
        self.assertEqual(inner.call_count, 3)

    def test_manual_priority_nested_and_crash_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}
            old = os.environ.get("T_GITLAB_AUTO_LOCK_DIR")
            os.environ["T_GITLAB_AUTO_LOCK_DIR"] = env["T_GITLAB_AUTO_LOCK_DIR"]
            try:
                with mr_lock(URL1, manual=True) as manual_ok:
                    self.assertTrue(manual_ok)
                    with mr_lock(URL1, manual=False) as auto_ok:
                        self.assertFalse(auto_ok)
                    with mr_lock(URL1, manual=True) as nested:
                        self.assertTrue(nested)
                other_result: list[bool] = []
                with mr_lock(URL1, manual=False) as auto_ok:
                    self.assertTrue(auto_ok)
                    def other() -> None:
                        with mr_lock(URL1, manual=False) as lock_ok:
                            other_result.append(lock_ok)
                    thread = threading.Thread(target=other)
                    thread.start()
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(other_result, [False])

                # A killed process releases its OS lock even though the file remains.
                script = (
                    "import os, sys, time\n"
                    f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
                    "from t_gitlab.auto_lock import mr_lock\n"
                    "with mr_lock(sys.argv[1], manual=True):\n"
                    "    print('locked', flush=True)\n"
                    "    os._exit(7)\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", script, URL1], env=env,
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(proc.returncode, 7, proc.stderr)
                with mr_lock(URL1, manual=False) as after_crash:
                    self.assertTrue(after_crash)
            finally:
                if old is None:
                    os.environ.pop("T_GITLAB_AUTO_LOCK_DIR", None)
                else:
                    os.environ["T_GITLAB_AUTO_LOCK_DIR"] = old


if __name__ == "__main__":
    unittest.main()
