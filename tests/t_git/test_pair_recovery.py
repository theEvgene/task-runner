"""Offline recovery contracts using real StateStore and retain-source journal."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_git import retain_source
from t_git.deliver_steps import execute_branch
from t_git.pair_adapter import PairAdapter
from t_git.pair_core import PairError, sync
from t_git.pair_merge import merge
from t_gitlab.state import StateStore
from test_retain_source import GitHub, MR, OTHER, PR, SHA


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "state")
        self.mapping = self.root / "mapping.json"
        self.mapping.write_text(json.dumps({"version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/group/app": "owner/app"}}), encoding="utf-8")
        self.github = GitHub()
        self.binding = {"source_branch": "feature/a", "target_branch": "main",
                        "authorize": ["restore-source"]}
        self.adapter = SimpleNamespace(binding=self.binding,
            config={"mapping_file": str(self.mapping), "authorize": ["restore-source"]},
            runner=self.github, git=SimpleNamespace(ancestor=lambda old, new: True),
            observe=self.observe, approval=self.approval)
        self.approved = False

    def observe(self):
        common = {"head_sha": SHA, "source_branch": "feature/a", "target_branch": "main",
                  "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}
        return {"github": {**common, "url": PR, "state": "merged", "source_sha": self.github.branch,
                            "merge_sha": "f" * 40, "target_sha": "f" * 40},
                "gitlab": {**common, "url": MR, "state": "open", "source_sha": SHA,
                            "merge_sha": None, "target_sha": "1" * 40}}

    def approval(self, snapshot):
        return {"observed_sha": SHA, "blockers": [] if self.approved else [
            {"code": "approval_rule_unsatisfied", "required": 1}]}

    def plan(self):
        return merge(self.adapter, "merge-001", True, None, self.store)["plan_sha256"]

    def apply(self, pin):
        return merge(self.adapter, "merge-001", False, pin, self.store)

    def assert_retained(self, result, pin):
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["ok"])
        self.assertFalse(result["merge_completed"])
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["plan_sha256"], pin)
        self.assertEqual(result["source_retention"]["outcome"], "source_preserved")
        self.assertEqual(result["snapshot"]["github"]["source_sha"], SHA)
        self.assertEqual(len(self.github.writes()), 1)

    def test_completed_retention_replays_original_blocked_receipt(self):
        pin = self.plan()
        first = self.apply(pin)
        self.assert_retained(first, pin)
        child = first["child_op_id"]
        self.assertEqual(self.store.get_operation(child)["status"], "completed")
        count = len(self.github.calls)
        # Replay is historical even after approval changes. No new mutation.
        self.approved = True
        second = self.apply(pin)
        self.assert_retained(second, pin)
        self.assertTrue(second["cached"])
        self.assertEqual(second["child_op_id"], child)
        self.assertEqual(len(self.github.calls), count)

    def test_lost_parent_response_recovers_existing_child_journal(self):
        pin = self.plan()
        original = retain_source.retain

        def lost(*args, **kwargs):
            result, code = original(*args, **kwargs)
            self.assertEqual(code, 0)
            raise TimeoutError("lost child response")

        with patch("t_git.pair_merge.retain_source.retain", side_effect=lost):
            first = self.apply(pin)
        self.assertEqual(first["exit_code"], 3)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(first["plan_sha256"], pin)
        child = first["child_op_id"]
        self.assertEqual(self.store.get_operation(child)["status"], "completed")
        second = self.apply(pin)
        self.assert_retained(second, pin)
        self.assertEqual(second["child_op_id"], child)
        self.assertTrue(second["source_retention"]["cached"])

    def test_unknown_post_is_not_replayed_and_later_readback_completes(self):
        pin = self.plan()
        self.github.post_mode = "timeout-absent"
        first = self.apply(pin)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(first["exit_code"], 3)
        self.assertEqual(self.apply(pin)["outcome"], "unknown")
        self.assertEqual(len(self.github.writes()), 1)
        self.github.branch = SHA
        self.assert_retained(self.apply(pin), pin)

    def test_readback_failure_after_retention_is_recoverable(self):
        pin = self.plan()
        actual_observe = self.adapter.observe
        original = retain_source.retain

        def completed(*args, **kwargs):
            result = original(*args, **kwargs)
            self.adapter.observe = lambda: (_ for _ in ()).throw(TimeoutError())
            return result

        with patch("t_git.pair_merge.retain_source.retain", side_effect=completed):
            first = self.apply(pin)
        self.assertEqual(first["outcome"], "unknown")
        self.adapter.observe = actual_observe
        self.assert_retained(self.apply(pin), pin)

    def test_unrelated_source_or_approval_drift_never_authorizes_second_write(self):
        pin = self.plan()
        self.github.post_mode = "timeout-absent"
        self.assertEqual(self.apply(pin)["outcome"], "unknown")
        self.github.branch = OTHER
        with self.assertRaisesRegex(PairError, "pair_plan_stale"):
            self.apply(pin)
        self.github.branch = SHA
        self.approved = True
        with self.assertRaisesRegex(PairError, "pair_plan_stale"):
            self.apply(pin)
        self.assertEqual(len(self.github.writes()), 1)

    def test_missing_source_change_before_dispatch_is_not_normalized(self):
        pin = self.plan()
        self.github.branch = SHA
        with self.assertRaisesRegex(PairError, "pair_plan_stale"):
            self.apply(pin)
        self.assertEqual(self.github.writes(), [])

    def test_actual_github_adapter_preflight_then_same_op_push(self):
        adapter = PairAdapter.__new__(PairAdapter)
        adapter.repo = self.root
        adapter.config = {"github_remote": "mirror", "source_branch": "feature/a"}
        adapter.pair = {"github": {"host": "github.example", "repo": "owner/app"}}
        adapter.check_inputs = lambda: None
        adapter.git = SimpleNamespace(ancestor=lambda old, new: True)
        binding = {"source_branch": "feature/a", "target_branch": "main",
                   "direction": "gitlab-to-github", "authorize": ["sync-source"]}
        snapshot = self.observe()
        snapshot["github"].update(state="open", head_sha=OTHER, source_sha=OTHER, merge_sha=None,
                                  target_sha=snapshot["gitlab"]["target_sha"])
        adapter.observe = lambda: copy.deepcopy(snapshot)
        remote = ["https://wrong.example/owner/app.git"]
        writes = []

        def runner(argv):
            if "rev-parse" in argv:
                return 0, str(self.root), ""
            if "get-url" in argv:
                return 0, remote[0] + "\n", ""
            if "push" in argv:
                self.assertTrue(self.store.get_operation("sync-001")["attempted"])
                writes.append(argv)
                snapshot["github"].update(head_sha=SHA, source_sha=SHA)
                return 0, "", ""
            raise AssertionError(argv)

        adapter.runner = runner

        def invoke(plan=False, pin=None):
            return sync(binding=binding, op_id="sync-001", plan_sha256=pin, plan_only=plan,
                        observe=adapter.observe, git=adapter.git, publish=adapter.publish, store=self.store)

        pin = invoke(plan=True)["plan_sha256"]
        with patch("t_git.pair_adapter.verify_github_repo"):
            first = invoke(pin=pin)
            self.assertEqual(first["error"]["code"], "github_push_destination_unproven")
            self.assertFalse(first["mutation_attempted"])
            self.assertFalse(self.store.get_operation("sync-001")["attempted"])
            self.assertEqual(writes, [])
            remote[0] = "https://github.example/owner/app.git"
            self.assertTrue(invoke(pin=pin)["ok"])
            self.assertEqual(len(writes), 1)
            self.assertTrue(invoke(pin=pin)["cached"])

    def test_branch_driver_marker_is_after_local_selection(self):
        calls = []
        config = {key: str(self.root) for key in ("receipt_dir", "worktree", "shared", "queue",
                  "key_file", "target_branch", "host", "project", "dialect", "lenovo_skill_dir",
                  "lenovo_python", "lenovo_checkout", "lenovo_worktree")}
        selection = {"commit": SHA, "base": OTHER, "branch": "feature/a"}

        def runner(argv):
            calls.append("driver")
            self.assertEqual(calls, ["mark", "driver"])
            return 0, json.dumps({"outcome": "published", "branch": "feature/a", "sha": SHA}), ""

        with patch("t_git.deliver_steps.resolve_selection", side_effect=PairError("selection-invalid")):
            with self.assertRaises(PairError):
                execute_branch(config, runner, "fixture", before_dispatch=lambda: calls.append("mark"))
        self.assertEqual(calls, [])
        with patch("t_git.deliver_steps.resolve_selection", return_value=selection):
            result = execute_branch(config, runner, "fixture", before_dispatch=lambda: calls.append("mark"))
        self.assertTrue(result["published"])
        self.assertEqual(calls, ["mark", "driver"])


if __name__ == "__main__":
    unittest.main()
