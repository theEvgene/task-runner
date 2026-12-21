"""Integration tests for real Store, Provider and auto-engine tick."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

try:
    from test_auto_provider import COMPLETE, FakeProviderGitLab, HOST, PROJECT, SHA1, URL, thread
except ImportError:  # pragma: no cover - package execution path
    from tests.t_gitlab.test_auto_provider import COMPLETE, FakeProviderGitLab, HOST, PROJECT, SHA1, URL, thread

from t_gitlab import auto_engine  # noqa: E402
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.remediation_guard import discussion_digest  # noqa: E402

NOW = 1_800_000_000.0


class AutoIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeProviderGitLab()
        self.fake.add_mr(11)
        self.provider = Provider(self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "auto.sqlite3")
        self.store.configure(host=HOST, project=PROJECT, target_branch="main", observe_only=False,
                             resolve_discussions=True, enabled=True, user_id=42)
        p = patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform)
        p.start()
        self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(self.tmp.name) / "locks")})
        env.start()
        self.addCleanup(env.stop)

    def tick(self) -> dict:
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform):
            return auto_engine.tick(self.store, self.provider, NOW)

    def row(self) -> dict:
        return self.store.get(URL)

    def test_no_approval_makes_zero_writes_even_with_rebase_threads_and_opt_in(self) -> None:
        self.fake.approvals = {"approved_by": [{"user": {"id": "55555555-5555-4555-8555-555555555555", "username": "bot"}}]}
        self.fake.mr["detailed_merge_status"] = "need_rebase"
        self.fake.ancestors.discard(("e" * 40, SHA1))
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.put_calls, [])
        self.assertEqual(self.fake.resolve_calls, [])
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.fake.rebase_calls, [])
        row = self.row()
        self.assertEqual(row["status"], "active")
        self.assertIsNone(row["pending"])
        self.assertIn("d1", json.loads(row["threads"]))

    def test_revoked_approval_after_first_resolve_stops_before_second_and_merge(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False), "d2": thread("d2", resolved=False)}
        revoked = {"done": False}

        def revoke(disc_id, disc):
            if not revoked["done"]:
                self.fake.approvals = {"approved_by": [{"user": {"id": "55555555-5555-4555-8555-555555555555", "username": "bot"}}]}
                revoked["done"] = True

        self.fake.on_put_resolve = revoke
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])
        self.assertEqual(self.fake.merge_calls, [])
        self.assertFalse(self.fake.discussions["d2"]["notes"][0]["resolved"])
        row = self.row()
        self.assertEqual(row["status"], "active")
        self.assertIsNone(row["pending"])
        writes = list(self.fake.put_calls)
        self.tick()
        self.assertEqual(self.fake.put_calls, writes)
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.row()["status"], "active")

    def test_already_resolved_thread_disappears_and_merge_only(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.resolve_calls, [])
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.mr["state"], "merged")
        row = self.row()
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(json.loads(row["threads"]), {})

    def test_pending_resolve_readback_applies_resolution_and_merges_once(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        digest = discussion_digest(self.fake.discussions["d1"])
        marker = {"action": "resolve", "discussion_id": "d1", "sha": SHA1,
                  "target_branch": "main", "threads": {"d1": digest}, "at": NOW - 1}
        self.store.update(URL, status="active", sha=SHA1, pending=json.dumps(marker), threads="{}")
        self.tick()
        self.assertEqual(self.fake.resolve_calls, [])
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.mr["state"], "merged")
        row = self.row()
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(json.loads(row["threads"]), {})

    def test_resolve_to_merge_resolves_in_order_then_merges(self) -> None:
        self.fake.discussions = {
            "d1": thread("d1", resolved=False),
            "d2": thread("d2", resolved=False),
        }
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual([d for d, _ in self.fake.resolve_calls], ["d1", "d2"])
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.mr["state"], "merged")
        kinds = [e["kind"] for e in self.store.history(50)]
        self.assertIn("resolved", kinds)
        self.assertIn("merged", kinds)
        row = self.row()
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(json.loads(row["threads"]), {})

    def test_new_resolved_comment_during_resolve_put_pauses_and_keeps_pending(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}

        def add_comment(disc_id, disc):
            if disc_id == "d1":
                self.fake.discussions["d2"] = thread("d2", resolved=True)

        self.fake.on_put_resolve = add_comment
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])
        self.assertEqual(self.fake.merge_calls, [])
        row = self.row()
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["paused_reason"], "unexpected_change")
        pending = json.loads(row["pending"])
        self.assertEqual(pending["action"], "resolve")
        self.assertEqual(pending["discussion_id"], "d1")
        writes = list(self.fake.put_calls)
        self.tick()
        self.assertEqual(self.fake.put_calls, writes)
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.row()["status"], "paused")


if __name__ == "__main__":
    unittest.main()
