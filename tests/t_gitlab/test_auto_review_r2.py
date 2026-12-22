"""Offline regressions for review findings on auto-merge provider reads/store."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from test_auto_provider import (  # noqa: E402
    HOST,
    PROJECT,
    SHA1,
    URL,
    FakeProviderGitLab,
)
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import ABSENT_TTL_SECONDS, Store  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

MR_PATH = f"/projects/{PROJECT.replace('/', '%2F')}/merge_requests/11"


class ReviewR2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeProviderGitLab()
        self.provider = Provider(self.fake)
        p = patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform)
        p.start()
        self.addCleanup(p.stop)

    def config(self, **overrides) -> dict:
        cfg = {
            "host": HOST, "project": PROJECT, "target_branch": "main",
            "observe_only": False, "resolve_discussions": True, "enabled": True,
            "user_id": 42,
        }
        cfg.update(overrides)
        return cfg

    def test_self_approval_excluded_by_user_id_when_usernames_absent(self) -> None:
        self.fake.user = {"id": 7, "username": None}
        self.fake.mr["author"] = {"id": 7}
        self.fake.approvals = {"approved_by": [{"user": {"id": 7, "username": "ghost"}}]}
        self.fake.approval_state = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}
        snap = self.provider.inspect(URL, self.config(user_id=7))
        self.assertTrue(snap["eligible"])
        self.assertFalse(snap["approved"])

        self.fake.approvals = {"approved_by": [{"user": {"id": 8, "username": "reviewer"}}]}
        external = self.provider.inspect(URL, self.config(user_id=7))
        self.assertTrue(external["eligible"])
        self.assertTrue(external["approved"])

    def test_transient_status_change_marks_transient_then_stable_retry(self) -> None:
        self.fake.mr["detailed_merge_status"] = "ci_still_running"
        original_get = self.fake.get
        reads = [0]

        def drift_second_mr_get(host, path):
            result = original_get(host, path)
            if path == MR_PATH:
                reads[0] += 1
                if reads[0] == 2:
                    return {**result, "detailed_merge_status": "mergeable"}
            return result

        self.fake.get = drift_second_mr_get
        snap = self.provider.inspect(URL, self.config())
        self.assertIs(snap.get("transient"), True)
        for key in ("eligible", "approved", "ci_passed", "mergeable", "merged"):
            self.assertFalse(snap[key])
        self.assertEqual((snap["sha"], snap["target_branch"], snap["threads"]), ("", "", {}))
        self.assertEqual(self.fake.put_calls, [])

        self.fake.get = original_get
        self.fake.mr["detailed_merge_status"] = "mergeable"
        stable = self.provider.inspect(URL, self.config())
        self.assertIsNot(stable.get("transient"), True)
        self.assertTrue(stable["eligible"])
        self.assertTrue(stable["mergeable"])
        self.assertTrue(stable["approved"])
        self.assertEqual(stable["sha"], SHA1)

    def test_transient_second_get_error_marks_transient(self) -> None:
        original_get = self.fake.get
        reads = [0]

        def error_second_mr_get(host, path):
            if path == MR_PATH:
                reads[0] += 1
                if reads[0] == 2:
                    raise TGitlabError("gitlab_unavailable", "temporary second read failure", exit_code=1)
            return original_get(host, path)

        self.fake.get = error_second_mr_get
        snap = self.provider.inspect(URL, self.config())
        self.assertIs(snap.get("transient"), True)
        for key in ("eligible", "approved", "ci_passed", "mergeable", "merged"):
            self.assertFalse(snap[key])
        self.assertEqual(self.fake.put_calls, [])

    def test_excluded_mr_survives_target_branch_change_beyond_absent_ttl(self) -> None:
        self.fake.add_mr(11)
        cfg = self.config()
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(
                enabled=True, host=HOST, project=PROJECT, target_branch="main",
                observe_only=False, resolve_discussions=False, user_id=42,
            )
            urls = self.provider.discover(cfg)
            self.assertEqual(urls, [URL])
            store.reconcile(urls, 1000)
            store.update(URL, excluded=True)
            store.event(URL, "excluded", 1000)

            self.fake.list_items[0]["target_branch"] = "release"
            later = 1000 + ABSENT_TTL_SECONDS * 2 + 1
            off_target = self.provider.discover(cfg)
            self.assertEqual(off_target, [URL])
            store.reconcile(off_target, later)
            row = store.get(URL)
            self.assertTrue(row["excluded"])
            self.assertIsNone(row["absent_since"])
            self.assertEqual([e["kind"] for e in store.history()], ["excluded"])

            self.fake.list_items[0]["target_branch"] = "main"
            rest = self.provider.discover(cfg)
            self.assertEqual(rest, [URL])
            store.reconcile(rest, later + 1)
            self.assertTrue(store.get(URL)["excluded"])
            self.assertEqual([e["kind"] for e in store.history()], ["excluded"])

    def test_username_only_approval_without_author_username_is_rejected(self) -> None:
        self.fake.user = {"id": 42}
        self.fake.mr["author"] = {"id": 42}
        self.fake.approvals = {"approved_by": [{"user": {"username": "ghost"}}]}
        self.fake.approval_rules = []
        snap = self.provider.inspect(URL, self.config())
        self.assertFalse(snap["approved"])

    def test_transient_drift_during_preflight_skips_without_pausing(self) -> None:
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {}
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "main", "author": {"id": 42, "username": "alice"}}]
        ready = self.provider.inspect(URL, self.config())
        self.assertTrue(ready["mergeable"])
        original_get = self.fake.get
        reads = [0]

        def drift_on_preflight_second_get(host, path):
            res = original_get(host, path)
            if "/merge_requests/" in path and path.rsplit("/", 1)[-1].isdigit():
                reads[0] += 1
                if reads[0] == 4:
                    return {**res, "detailed_merge_status": "ci_still_running"}
            return res

        self.fake.get = drift_on_preflight_second_get
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config())
            store.reconcile([URL], 900)
            s1 = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s1["ok"])
            self.assertEqual(self.fake.put_calls, [])
            row = store.get(URL)
            self.assertEqual(row["status"], "active")
            self.assertIsNone(row["pending"])

            self.fake.get = original_get
            s2 = auto_engine.tick(store, self.provider, 1300)
            self.assertTrue(s2["ok"])
            self.assertEqual(store.get(URL)["status"], "merged")

    def test_resolved_discussion_edit_skips_write_and_refreshes_with_wait(self) -> None:
        from test_auto_provider import thread
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {"d1": thread("d1", resolved=True, body="initial")}
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "main", "author": {"id": 42, "username": "alice"}}]
        orig_paginate = self.fake.paginate
        calls = [0]

        def edit_closed_before_preflight(host, path, *a, **kw):
            res = orig_paginate(host, path, *a, **kw)
            if path.endswith("/discussions"):
                calls[0] += 1
                if calls[0] == 2:
                    self.fake.discussions["d1"]["notes"][0]["body"] = "edited"
                    return orig_paginate(host, path, *a, **kw)
            return res

        self.fake.paginate = edit_closed_before_preflight
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config())
            s1 = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s1["ok"])
            self.assertEqual(self.fake.put_calls, [])
            self.assertEqual(self.fake.merge_calls, [])
            row = store.get(URL)
            self.assertEqual((row["status"], row.get("paused_reason"), row["pending"]), ("active", None, None))

            s2 = auto_engine.tick(store, self.provider, 1300)
            self.assertTrue(s2["ok"])
            self.assertEqual(self.fake.put_calls, [])
            self.assertEqual(self.fake.merge_calls, [])
            self.assertIn({"url": URL, "event": "waiting", "reason": "threads_changed"}, s2["events"])
            row = store.get(URL)
            self.assertEqual((row["status"], row.get("paused_reason"), row["pending"]), ("active", None, None))

            s3 = auto_engine.tick(store, self.provider, 1600)
            self.assertTrue(s3["ok"])
            self.assertEqual(store.get(URL)["status"], "merged")

    def test_closed_discussion_edit_after_resolve_refreshes_and_waits_without_merge(self) -> None:
        import json

        from test_auto_provider import thread
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {"d1": thread("d1", resolved=False, body="open-a"), "d2": thread("d2", resolved=True, body="closed-b")}
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "main", "author": {"id": 42, "username": "alice"}}]
        orig_inspect = self.provider.inspect
        n = [0]

        def mutate_b_on_post_resolve(url, cfg):
            n[0] += 1
            if n[0] == 3:
                self.fake.discussions["d2"]["notes"][0]["body"] = "edited-b"
            return orig_inspect(url, cfg)

        self.provider.inspect = mutate_b_on_post_resolve
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config())
            s1 = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s1["ok"])
            self.assertEqual(self.fake.merge_calls, [])
            self.assertIn({"url": URL, "event": "waiting", "reason": "threads_changed"}, s1["events"])
            row = store.get(URL)
            self.assertEqual((row["status"], row.get("paused_reason"), row["pending"]), ("active", None, None))
            self.assertEqual(json.loads(row["all_threads"]), orig_inspect(URL, self.config())["all_threads"])

            s2 = auto_engine.tick(store, self.provider, 1300)
            self.assertTrue(s2["ok"])
            self.assertEqual(store.get(URL)["status"], "merged")

    def test_closed_discussion_edit_during_resolve_recovery_pauses_without_merge(self) -> None:
        import json
        from test_auto_provider import SHA1, thread
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {"d1": thread("d1", resolved=False, body="open-a"), "d2": thread("d2", resolved=True, body="closed-b")}
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "main", "author": {"id": 42, "username": "alice"}}]
        snap0 = self.provider.inspect(URL, self.config())
        self.fake.discussions["d1"]["notes"][0]["resolved"] = True
        self.fake.discussions["d2"]["notes"][0]["body"] = "edited-b"
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config())
            store.reconcile([URL], 900)
            store.update(
                URL,
                status="active",
                sha=SHA1,
                threads=json.dumps(snap0["threads"], sort_keys=True),
                all_threads=json.dumps(snap0["all_threads"], sort_keys=True),
                pending=json.dumps({"action": "resolve", "discussion_id": "d1", "sha": SHA1, "target_branch": "main", "threads": snap0["threads"]}),
            )
            s = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s["ok"])
            self.assertEqual(self.fake.merge_calls, [])
            row = store.get(URL)
            self.assertEqual(row["status"], "paused")
            self.assertIsNotNone(row["pending"])

    def test_closed_discussion_edit_during_rebase_recovery_pauses_without_merge(self) -> None:
        import json
        from test_auto_provider import SHA1, SHA2, thread
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {"d2": thread("d2", resolved=True, body="closed-b")}
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "main", "author": {"id": 42, "username": "alice"}}]
        snap0 = self.provider.inspect(URL, self.config())
        self.fake.mr["sha"] = SHA2
        self.fake.discussions["d2"]["notes"][0]["body"] = "edited-b"
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config())
            store.reconcile([URL], 900)
            store.update(
                URL,
                status="active",
                sha=SHA1,
                threads="{}",
                all_threads=json.dumps(snap0["all_threads"], sort_keys=True),
                pending=json.dumps({"action": "rebase", "sha": SHA1, "target_branch": "main", "threads": {}}),
            )
            s = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s["ok"])
            self.assertEqual(self.fake.merge_calls, [])
            row = store.get(URL)
            self.assertEqual(row["status"], "paused")
            self.assertIsNotNone(row["pending"])

    def test_unseen_off_target_mr_is_skipped_and_processed_after_profile_switch(self) -> None:
        from t_gitlab import auto_engine
        from t_gitlab.auto_store import Store

        self.fake.discussions = {}
        self.fake.mr["target_branch"] = "release"
        self.fake.list_items = [{"iid": 12, "web_url": URL, "state": "opened", "target_branch": "release", "author": {"id": 42, "username": "alice"}}]
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "auto.sqlite3")
            store.configure(**self.config(target_branch="main"))
            s1 = auto_engine.tick(store, self.provider, 1000)
            self.assertTrue(s1["ok"])
            self.assertEqual(self.fake.merge_calls, [])
            self.assertNotEqual(store.get(URL)["status"], "paused")
            store.configure(target_branch="release")
            s2 = auto_engine.tick(store, self.provider, 1300)
            self.assertTrue(s2["ok"])
            self.assertEqual(store.get(URL)["status"], "merged")


if __name__ == "__main__":
    unittest.main()
