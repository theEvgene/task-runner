"""Offline SQLite regression: legacy paused sha_changed recovers after restart.

A row left paused with the legacy ``sha_changed`` reason must not stay stuck
after a new runtime starts. On the next eligible tick the engine refreshes the
stored baseline to the new head SHA without any GitLab write and waits one
cycle; a later tick then merges the current SHA through normal eligibility
gates. No operator action is involved. Real SQLite and the real Provider run
against the offline fake GitLab client only.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_auto_provider import (  # noqa: E402
    FakeProviderGitLab,
    HOST,
    PROJECT,
    SHA1,
    SHA2,
    TARGET_TIP,
    URL,
)

from t_gitlab import auto_engine  # noqa: E402
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402

NOW = 1_800_000_000.0


class LegacyPausedShaChangedRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeProviderGitLab()
        self.fake.add_mr(11)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "auto.sqlite3"
        env = patch.dict(
            os.environ,
            {"T_GITLAB_AUTO_LOCK_DIR": str(Path(self.tmp.name) / "locks")},
        )
        env.start()
        self.addCleanup(env.stop)

        store = Store(self.db_path)
        store.configure(
            host=HOST,
            project=PROJECT,
            target_branch="main",
            observe_only=False,
            resolve_discussions=True,
            enabled=True,
            user_id=42,
        )
        # Persisted state written by an older runtime: the MR was paused with
        # sha_changed after a push changed the head away from SHA1.
        store.update(
            URL,
            excluded=False,
            status="paused",
            paused_reason="sha_changed",
            absent_since=None,
            sha=SHA1,
            pending=None,
            threads="{}",
            all_threads="{}",
        )
        store.event(URL, "paused", NOW - 600)

    def tick(self, now: float) -> dict:
        with patch(
            "t_gitlab.devplatform.read_devplatform",
            side_effect=self.fake.read_devplatform,
        ):
            return auto_engine.tick(self.store, self.provider, now)

    def simulate_push_and_ready_current_sha(self) -> None:
        self.fake.mr["sha"] = SHA2
        self.fake.branches["feat/1"] = {"commit": {"id": SHA2}}
        self.fake.ancestors.add((TARGET_TIP, SHA2))
        self.fake.pipelines.append({"id": 8, "sha": SHA2, "status": "success"})
        self.fake.details[8] = {"id": 8, "sha": SHA2, "status": "success"}

    def test_disable_before_refresh_transaction_preserves_pause(self):
        self.simulate_push_and_ready_current_sha()
        self.store = Store(self.db_path)
        self.provider = Provider(self.fake)
        update = self.store.update

        def disable_then_update(url, **fields):
            Store(self.db_path).configure(enabled=False)
            return update(url, **fields)

        with patch.object(self.store, "update", side_effect=disable_then_update) as intercepted:
            result = self.tick(NOW)
        intercepted.assert_called_once()
        self.assertEqual(result["blocked"], "scope_changed")
        row = self.store.get(URL)
        self.assertEqual((row["status"], row["paused_reason"], row["sha"]),
                         ("paused", "sha_changed", SHA1))
        self.assertEqual(self.fake.put_calls, [])

    def test_legacy_paused_sha_changed_recovers_after_restart_without_manual_action(self) -> None:
        self.simulate_push_and_ready_current_sha()

        # Process restart: a fresh Store and Provider open the same SQLite file.
        self.store = Store(self.db_path)
        self.provider = Provider(self.fake)
        legacy = self.store.get(URL)
        self.assertEqual(
            (legacy["status"], legacy["paused_reason"], legacy["sha"], legacy["pending"]),
            ("paused", "sha_changed", SHA1, None),
        )

        # First tick after restart: validate and refresh the baseline only.
        first = self.tick(NOW)
        self.assertTrue(first["ok"], first)
        self.assertIsNone(first["blocked"])
        self.assertEqual(self.fake.put_calls, [])
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.fake.rebase_calls, [])
        self.assertEqual(self.fake.resolve_calls, [])
        self.assertEqual(self.fake.mr["state"], "opened")
        row = self.store.get(URL)
        self.assertEqual(
            (row["status"], row["paused_reason"], row["sha"], row["pending"]),
            ("active", None, SHA2, None),
        )
        self.assertEqual(json.loads(row["threads"]), {})

        # Next tick: current-SHA eligibility already holds, so it merges once.
        second = self.tick(NOW + auto_engine.TICK_SECONDS)
        self.assertTrue(second["ok"], second)
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.merge_calls[0].get("sha"), SHA2)
        self.assertEqual(self.fake.mr["state"], "merged")
        row = self.store.get(URL)
        self.assertEqual(
            (row["status"], row["paused_reason"], row["sha"], row["pending"]),
            ("merged", None, SHA2, None),
        )
        kinds = [event["kind"] for event in self.store.history(50)]
        self.assertIn("merged", kinds)

        # No duplicate merge on a later tick.
        writes = len(self.fake.put_calls)
        third = self.tick(NOW + 2 * auto_engine.TICK_SECONDS)
        self.assertTrue(third["ok"], third)
        self.assertEqual(len(self.fake.put_calls), writes)
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.store.get(URL)["status"], "merged")


if __name__ == "__main__":
    unittest.main()
