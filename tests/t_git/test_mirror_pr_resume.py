"""Offline idempotent resume/partial-failure tests for mirror-pr."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.mirror_pr import run_mirror_pr

from mirror_pr_fixture import FakeAdapter, RepoFixture


class MirrorPrResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = RepoFixture(self.root)
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_pr(self, adapter: FakeAdapter, **kwargs):
        defaults = {"op_id": "mirror-resume-1", "mode": "draft",
                    "squash": False, "state_dir": self.state_dir}
        defaults.update(kwargs)
        return run_mirror_pr(adapter, **defaults)

    def test_unknown_mr_create_resumes_without_duplicate_mr(self):
        adapter = FakeAdapter(self.fixture)
        adapter.fail_mr_create_after = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertFalse(first["ok"])
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(first["error"]["code"], "mirror-pr-adapter-error")
        self.assertEqual(adapter.counts["create_mr"], 1)
        self.assertIsNotNone(adapter.mr)
        self.assertEqual([a["kind"] for a in first["next_actions"]], ["resume"])
        self.assertEqual(first["next_actions"][0]["args"]["op_id"],
                         "mirror-resume-1")

        second, code = self.run_pr(adapter)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertTrue(second["resumed"])
        self.assertEqual(second["outcome"], "mirrored")
        self.assertEqual(second["mr"]["url"], adapter.mr["url"])
        self.assertEqual(adapter.counts["create_mr"], 1)
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["prepare"], 1)
        self.assertEqual(adapter.counts["sync_base"], 1)
        self.assertEqual(second["steps"]["mr"]["verified"], True)
        self.assertFalse(second["steps"]["mr"]["created"])

        third, code = self.run_pr(adapter)
        self.assertEqual(code, 0, third)
        self.assertTrue(third["cached"])
        self.assertEqual(adapter.counts["create_mr"], 1)

    def test_unknown_github_push_reads_back_then_completes_without_repeat(self):
        adapter = FakeAdapter(self.fixture)
        adapter.fail_github_push_after = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.github_branch, adapter.plans[0]["new_head_sha"])

        second, code = self.run_pr(adapter)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["resumed"])
        self.assertEqual(second["outcome"], "mirrored")
        self.assertTrue(second["steps"]["github_push"]["verified"])
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["create_mr"], 1)

    def test_unknown_write_without_readback_proof_refuses_duplicate(self):
        adapter = FakeAdapter(self.fixture)
        adapter.fail_github_push_before = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.github_branch, self.fixture.old_head)

        second, code = self.run_pr(adapter)
        self.assertEqual(code, 3, second)
        self.assertEqual(second["outcome"], "unknown")
        self.assertEqual(second["error"]["code"], "mirror-pr-write-unknown")
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)

    def test_stale_mirror_base_after_attempted_sync_is_unknown_then_readback(self):
        adapter = FakeAdapter(self.fixture)
        adapter.ignore_sync = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(first["error"]["code"], "mirror-pr-stale-base")
        self.assertEqual(first["error"]["details"]["reason"],
                         "github-mirror-master-mismatch")
        self.assertEqual(adapter.counts["push_github"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)

        # The base is now observed at the expected GitLab SHA; the attempted
        # base sync is recovered by readback, not repeated.
        adapter.ignore_sync = False
        adapter.github_master = self.fixture.new_base
        second, code = self.run_pr(adapter)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["resumed"])
        self.assertTrue(second["steps"]["base_sync"]["verified"])
        self.assertTrue(second["steps"]["base_sync"].get("recovered_by_readback"))
        self.assertEqual(second["steps"]["base_sync"]["from_sha"],
                         self.fixture.old_base)
        self.assertEqual(second["steps"]["base_sync"]["to_sha"],
                         self.fixture.new_base)
        self.assertEqual(adapter.counts["sync_base"], 1)

    def test_attempted_base_sync_recovery_refuses_when_both_bases_moved_past_target(self):
        adapter = FakeAdapter(self.fixture)
        adapter.ignore_sync = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["error"]["code"], "mirror-pr-stale-base")
        self.assertTrue(first["steps"]["base_sync"]["attempted"])
        self.assertFalse(first["steps"]["base_sync"]["verified"])

        third = self.fixture.advance_master("third.txt", "third\n")
        adapter.github_master = third
        adapter.gitlab_master = third
        adapter.ignore_sync = False
        second, code = self.run_pr(adapter)
        self.assertEqual(code, 3, second)
        self.assertEqual(second["outcome"], "unknown")
        self.assertEqual(second["error"]["code"],
                         "mirror-pr-base-sync-unproven")
        self.assertEqual(second["error"]["details"], {
            "from_sha": self.fixture.old_base,
            "to_sha": self.fixture.new_base,
            "observed_github_sha": third,
            "observed_gitlab_sha": third,
        })
        self.assertEqual(adapter.counts["sync_base"], 1)
        self.assertEqual(adapter.counts["push_github"], 0)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)
        step = second["steps"]["base_sync"]
        self.assertTrue(step["attempted"])
        self.assertFalse(step["verified"])
        self.assertEqual(step["from_sha"], self.fixture.old_base)
        self.assertEqual(step["to_sha"], self.fixture.new_base)

    def test_resume_reuses_saved_plan_after_gitlab_push_unknown(self):
        adapter = FakeAdapter(self.fixture)
        adapter.fail_gitlab_push_before = True
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["create_mr"], 0)
        new_head = adapter.plans[0]["new_head_sha"]

        # Readback shows the GitHub branch at new_head and GitLab absent; an
        # attempted GitLab push without readback proof is never repeated.
        adapter.gitlab_branch = new_head
        second, code = self.run_pr(adapter)
        self.assertEqual(code, 0, second)
        self.assertEqual(second["outcome"], "mirrored")
        self.assertEqual(adapter.counts["prepare"], 1)
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["create_mr"], 1)


if __name__ == "__main__":
    unittest.main()
