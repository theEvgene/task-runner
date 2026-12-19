"""Offline orchestrator regression tests for t-git mirror-pr."""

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


class MirrorPrTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = RepoFixture(self.root)
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def adapter(self) -> FakeAdapter:
        return FakeAdapter(self.fixture)

    def run_pr(self, adapter: FakeAdapter, **kwargs):
        defaults = {"op_id": "mirror-op-1", "mode": "draft", "squash": False,
                    "state_dir": self.state_dir}
        defaults.update(kwargs)
        return run_mirror_pr(adapter, **defaults)

    def test_happy_path_draft_squash(self):
        adapter = self.adapter()
        adapter.gitlab_ci = {
            "state": "none", "complete": True, "pinned": True}
        result, code = self.run_pr(adapter, mode="draft", squash=True)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "mirrored")
        self.assertEqual(result["mode"], "draft")
        self.assertTrue(result["draft"])
        self.assertFalse(result["ready_applied"])
        self.assertFalse(result["cached"])
        self.assertFalse(result["resumed"])
        self.assertEqual(result["sync"]["new_head_sha"], adapter.github_branch)
        self.assertEqual(result["sync"]["new_head_sha"], adapter.gitlab_branch)
        self.assertEqual(adapter.github_master, self.fixture.new_base)
        self.assertEqual(adapter.counts["sync_base"], 1)
        self.assertEqual(adapter.counts["prepare"], 1)
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["create_mr"], 1)
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertEqual(adapter.set_drafts, [])
        plan = result["plan"]
        self.assertTrue(plan["squash"])
        self.assertNotEqual(plan["new_head_sha"], self.fixture.old_head)
        self.assertEqual(plan["change_set_before"]["paths"],
                         ["feature-a.txt", "feature-b.txt"])
        self.assertEqual(plan["change_set_after"]["paths"],
                         ["feature-a.txt", "feature-b.txt"])
        self.assertEqual(plan["change_set_before"]["digest"],
                         plan["change_set_after"]["digest"])
        self.assertTrue(result["checks"]["rewrite_equivalence"]["proven"])
        self.assertEqual(
            result["checks"]["provider_equivalence"]["verdict"], "exact")
        self.assertTrue(result["checks"]["ready_gate"]["allowed"])
        self.assertTrue(result["mr"]["draft"])
        self.assertIn("/merge_requests/1", result["mr"]["url"])
        for step in ("base_sync", "github_push", "gitlab_push", "mr"):
            self.assertTrue(result["steps"][step]["verified"], step)

    def test_happy_path_ready_if_clean_promotes_only_after_proof(self):
        adapter = self.adapter()
        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        adapter.github_ci = {"state": "none"}
        result, code = self.run_pr(adapter, mode="ready-if-clean")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outcome"], "mirrored")
        self.assertTrue(result["ready_applied"])
        self.assertFalse(result["draft"])
        self.assertFalse(result["mr"]["draft"])
        self.assertEqual(adapter.counts["create_mr"], 1)
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertEqual(adapter.set_drafts,
                         [(result["mr"]["url"], False)])
        self.assertTrue(result["checks"]["provider_equivalence"]["proven"])
        self.assertTrue(result["checks"]["ready_gate"]["allowed"])
        self.assertIn({"kind": "review", "command": "t-gitlab merge-mr"},
                      [{"kind": a["kind"], "command": a["command"]}
                       for a in result["next_actions"]])

    def test_ready_if_clean_blocked_then_same_op_resumes_to_ready(self):
        adapter = self.adapter()
        adapter.gitlab_ci = {"state": "running"}
        first, code = self.run_pr(adapter, mode="ready-if-clean")
        self.assertEqual(code, 1, first)
        self.assertFalse(first["ok"])
        self.assertEqual(first["outcome"], "draft_only")
        self.assertTrue(first["ready_blocked"])
        self.assertTrue(first["mr"]["draft"])
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertFalse(first["checks"]["ready_gate"]["allowed"])

        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        second, code = self.run_pr(adapter, mode="ready-if-clean")
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertTrue(second["ready_applied"])
        self.assertTrue(second["resumed"])
        self.assertFalse(second["draft"])
        self.assertFalse(second["mr"]["draft"])
        self.assertEqual(adapter.counts["prepare"], 1)
        self.assertEqual(adapter.counts["push_github"], 1)
        self.assertEqual(adapter.counts["push_gitlab"], 1)
        self.assertEqual(adapter.counts["create_mr"], 1)
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertEqual(second["mr"]["url"], first["mr"]["url"])

    def test_stale_base_refused_before_feature_write(self):
        adapter = self.adapter()
        moved = self.fixture.advance_master()

        def advance(active: FakeAdapter) -> None:
            active.gitlab_master = moved

        adapter.after_prepare = advance
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 4, result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["error"]["code"], "mirror-pr-stale-base")
        self.assertEqual(result["error"]["details"]["reason"],
                         "gitlab-remote-master-moved")
        self.assertEqual(result["error"]["details"]["gitlab_master_sha"], moved)
        self.assertEqual(adapter.counts["push_github"], 0)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)

    def test_sha_drift_before_write_refuses_without_push(self):
        adapter = self.adapter()
        drifted = "9" * 40
        adapter.branch_reads = [
            {"github": self.fixture.old_head, "gitlab": None},
            {"github": drifted, "gitlab": None},
        ]
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 4, result)
        self.assertEqual(result["error"]["code"], "mirror-pr-sha-drift")
        self.assertEqual(result["error"]["details"]["expected"],
                         self.fixture.old_head)
        self.assertEqual(result["error"]["details"]["observed"], drifted)
        self.assertEqual(adapter.counts["push_github"], 0)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)

    def test_extraneous_provider_diff_is_detected(self):
        adapter = self.adapter()
        adapter.mirror_overrides["gitlab"] = {
            "change_set": {
                "base_sha": self.fixture.new_base,
                "head_sha": self.fixture.old_head,
                "paths": ["feature-a.txt", "feature-b.txt", "evil.txt"],
                "digest": "0" * 64,
            }
        }
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 4, result)
        self.assertEqual(result["error"]["code"], "mirror-pr-extraneous-change")
        self.assertEqual(result["error"]["details"]["extra_paths"], ["evil.txt"])
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertEqual(adapter.counts["create_mr"], 1)

    def test_ready_transition_forbidden_when_existing_mr_not_draft_and_gate_fails(self):
        adapter = self.adapter()
        adapter.mr = {
            "url": "https://gitlab.example/group/app/-/merge_requests/7",
            "draft": False, "title": "Existing", "source_branch": "feature/topic",
            "target_branch": "master", "head_sha": self.fixture.old_head,
        }
        adapter.gitlab_ci = {"state": "failed"}
        result, code = self.run_pr(adapter, mode="ready-if-clean")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-draft-removal-forbidden")
        self.assertEqual(adapter.counts["create_mr"], 0)
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertFalse(adapter.mr["draft"])

    def test_cached_completed_replay_returns_saved_receipt(self):
        adapter = self.adapter()
        first, code = self.run_pr(adapter, squash=True)
        self.assertEqual(code, 0, first)
        counts = dict(adapter.counts)
        second, code = self.run_pr(adapter, squash=True)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["cached"])
        self.assertTrue(second["resumed"])
        self.assertEqual(second["outcome"], "mirrored")
        self.assertEqual(second["mr"]["url"], first["mr"]["url"])
        self.assertEqual(adapter.counts, counts)

    def test_same_op_id_with_different_request_is_refused(self):
        adapter = self.adapter()
        _, code = self.run_pr(adapter)
        self.assertEqual(code, 0)
        counts = dict(adapter.counts)
        result, code = self.run_pr(adapter, mode="ready-if-clean")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-operation-request-conflict")
        self.assertEqual(adapter.counts, counts)

    def test_plan_only_reads_and_plans_without_writes_or_state(self):
        adapter = self.adapter()
        adapter.github_master = self.fixture.new_base
        state = self.root / "plan-state"
        result, code = self.run_pr(adapter, state_dir=state, plan_only=True,
                                   squash=True)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["planned"])
        self.assertEqual(result["outcome"], "planned")
        self.assertTrue(result["plan"]["equivalence"]["proven"])
        self.assertEqual(adapter.counts["push_github"], 0)
        self.assertEqual(adapter.counts["push_gitlab"], 0)
        self.assertEqual(adapter.counts["create_mr"], 0)
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertFalse(state.exists())

    def test_gitlab_branch_drift_before_github_push_is_refused_without_writes(self):
        cases = {
            "absent-initial": (None, "7" * 40),
            "present-initial": (self.fixture.old_head, "8" * 40),
        }
        for name, (initial, drifted) in cases.items():
            with self.subTest(name=name):
                case_root = self.root / name
                case_root.mkdir()
                fixture = RepoFixture(case_root)
                adapter = FakeAdapter(fixture)
                old_head = fixture.old_head
                adapter.gitlab_branch = initial
                adapter.branch_reads = [
                    {"github": old_head, "gitlab": initial},
                    {"github": old_head, "gitlab": drifted},
                ]
                result, code = self.run_pr(
                    adapter, state_dir=case_root / "state")
                self.assertEqual(code, 4, result)
                self.assertEqual(result["error"]["code"], "mirror-pr-sha-drift")
                details = result["error"]["details"]
                self.assertEqual(details["ref"], "gitlab:feature/topic")
                self.assertEqual(details["phase"], "before-github-push-write")
                self.assertEqual(details["expected"], initial)
                self.assertEqual(details["observed"], drifted)
                self.assertEqual(adapter.counts["push_github"], 0)
                self.assertEqual(adapter.counts["push_gitlab"], 0)
                self.assertEqual(adapter.counts["create_mr"], 0)

    def test_non_base_target_branch_is_refused(self):
        adapter = self.adapter()
        adapter.target_branch = "develop"
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-target-branch-invalid")
        self.assertEqual(adapter.counts["observe_base"], 0)
        self.assertEqual(adapter.counts["prepare"], 0)


if __name__ == "__main__":
    unittest.main()
