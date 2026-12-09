"""Consumer boundary: delivery anchors come from the snapshot, not the mapping.

The pair config row carries provider identity only (host and project). A real
``PairAdapter`` must therefore take branch names, the target base and the old
head from the fresh provider snapshot, and hand the existing signed branch
publisher a config that the real ``validate_config`` accepts.
"""

from __future__ import annotations

import copy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "dell_lan")]

import t_git.deliver_steps as deliver_steps
from t_git.deliver_config import validate_config
from t_git.pair_adapter import PairAdapter
from t_git.pair_contract import PairError
from t_git.pair_core import child_operation_id


class PairDeliveryAnchorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.repo = self.root / "worktree"
        self.repo.mkdir()
        self.share = self.root / "shared"
        self.share.mkdir()
        self.old, self.new, self.base = "1" * 40, "2" * 40, "3" * 40
        self.snapshot = {"gitlab": {"state": "open", "head_sha": self.old,
                                    "source_sha": self.old, "target_sha": self.base,
                                    "source_branch": "feature/deep", "target_branch": "main"}}
        self.action = {"destination": "gitlab", "expected_old_sha": self.old,
                       "desired_sha": self.new, "expected_target_sha": self.base,
                       "artifact_sha256": "a" * 64, "publication_plan_sha256": "b" * 64,
                       "tree_sha": "c" * 40, "worktree": str(self.root / "artifact"),
                       "rewrite_proved": True}
        adapter = PairAdapter.__new__(PairAdapter)
        adapter.repo = self.repo
        adapter.config = {"delivery": {
            "lenovo_checkout": str(self.root / "lenovo-repo"),
            "lenovo_worktree": str(self.root / "lenovo-worktree"),
            "receipt_dir": str(self.root / "receipts"), "dialect": "powershell"}}
        adapter.route = {"shared_dell_dir": str(self.share),
                         "queue_dir": str(self.share / "queue"),
                         "key_file": str(self.root / "key"), "key_format": "raw",
                         "lenovo_python": sys.executable,
                         "lenovo_checkout": str(ROOT)}
        # Identity-only mapping row: reading branch anchors or leases from it
        # raises instead of silently publishing to a guessed branch.
        adapter.pair = {"gitlab": {"host": "gitlab.example", "project": "team/app"}}
        adapter.check_inputs = lambda: None
        adapter.observe = lambda: copy.deepcopy(self.snapshot)
        adapter.git = SimpleNamespace(ancestor=lambda old, new: True)
        adapter.runner = lambda argv: (0, "", "")
        self.adapter = adapter
        self.captured = None

    def capture(self, config, runner, token, *, before_dispatch=None):
        # Bind the real branch-publisher contract, not a test double.
        self.captured = validate_config(config)
        return {"result": {}}

    def dispatch(self, rewrite):
        with patch.object(deliver_steps, "execute_branch", self.capture):
            if rewrite:
                self.adapter.publish_rewrite(self.action, self.snapshot, "op-1",
                                             lambda *args: None)
            else:
                self.adapter.push_gitlab(self.action, self.snapshot, "op-1",
                                         lambda *args: None)
        return self.captured

    def test_fast_forward_delivery_uses_snapshot_anchors(self):
        config = self.dispatch(rewrite=False)
        self.assertEqual(config["host"], "gitlab.example")
        self.assertEqual(config["project"], "team/app")
        self.assertEqual(config["branch"], "feature/deep")
        self.assertEqual(config["target_branch"], "main")
        self.assertEqual(config["base"], self.base)
        self.assertEqual(config["commit"], self.new)
        self.assertEqual(config["expected_remote_sha"], self.old)
        self.assertEqual(config["authorize"], ["import", "push"])
        self.assertNotIn("history", config)

    def test_rewrite_delivery_uses_snapshot_anchors_and_exact_proof(self):
        config = self.dispatch(rewrite=True)
        self.assertEqual(set(self.adapter.pair["gitlab"]), {"host", "project"})
        self.assertEqual(config["branch"], "feature/deep")
        self.assertEqual(config["target_branch"], "main")
        self.assertEqual(config["base"], self.base)
        self.assertEqual(config["authorize"], ["import", "push", "publish-rewrite"])
        self.assertEqual(config["history"], "rewritten")
        self.assertEqual(config["rewrite"], {
            "artifact_sha256": "a" * 64, "plan_sha256": "b" * 64,
            "expected_old_sha": self.old, "expected_base_sha": self.base,
            "tree_sha": "c" * 40})
        self.assertEqual(config["worktree"], str(self.root / "artifact"))

    def refusal_dispatch(self, result, op_id="op-1"):
        modes = []

        def execute(config, runner, token, *, before_dispatch=None):
            before_dispatch()
            return result

        with patch.object(deliver_steps, "execute_branch", execute):
            try:
                outcome = self.adapter.push_gitlab(self.action, self.snapshot, op_id,
                                                   lambda mode="sent": modes.append(mode))
            except PairError as error:
                outcome = error
        return outcome, modes

    def test_definitive_not_started_refusal_releases_its_reservation(self):
        child = child_operation_id("op-1")
        error, modes = self.refusal_dispatch({
            "exit": 1, "result": {"operationId": child, "dispatchState": "not_started",
                                  "outcome": "refused", "jobId": None, "candidates": [],
                                  "resubmit": None, "reason": "pre_submit_guard_refused"}})
        self.assertIsInstance(error, PairError)
        self.assertEqual((error.code, error.exit_code), ("pre_submit_guard_refused", 1))
        self.assertEqual(modes, ["delegated", "not_started"])

    def test_incomplete_refusal_proof_keeps_the_reservation(self):
        child = child_operation_id("op-1")
        for result in (
                {"operationId": child, "dispatchState": "not_started", "outcome": "refused",
                 "jobId": "job-1", "candidates": [], "resubmit": None, "reason": "guard"},
                {"operationId": child, "dispatchState": "not_started", "outcome": "refused",
                 "candidates": [], "resubmit": None, "reason": "guard"},
                {"operationId": "another-child", "dispatchState": "not_started",
                 "outcome": "refused", "jobId": None, "candidates": [], "resubmit": None,
                 "reason": "guard"}):
            with self.subTest(result=result):
                outcome, modes = self.refusal_dispatch({"exit": 1, "result": result})
                self.assertNotIsInstance(outcome, PairError)
                self.assertEqual(modes, ["delegated"])

    def test_unknown_dispatch_keeps_the_reservation(self):
        child = child_operation_id("op-1")
        outcome, modes = self.refusal_dispatch(
            {"exit": 1, "result": {"operationId": child, "dispatchState": "attempted"}})
        self.assertNotIsInstance(outcome, PairError)
        self.assertEqual(modes, ["delegated", "sent"])


if __name__ == "__main__":
    unittest.main()
