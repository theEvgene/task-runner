"""Receipt guidance: a blocked plan replans; an attempted write resumes read-only."""
import copy
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.sync_base import next_actions
from t_git.sync_base_core import SyncError, sync
from t_git.retain_source import state_directory

OLD, NEW = "1" * 40, "2" * 40


class Store:
    def __init__(self):
        self.rows = {}

    @contextmanager
    def operation_lock(self, op_id):
        yield

    def get_operation(self, op_id):
        return copy.deepcopy(self.rows.get(op_id))

    def upsert_operation(self, op_id, fields):
        self.rows.setdefault(op_id, {}).update(copy.deepcopy(fields))


class Source:
    def __init__(self, job="plan"):
        self.repo = "source"
        self.tip = NEW
        self.evidence = {"sha": NEW, "job_id": job, "provenance": "fixture"}

    def assert_fresh(self, *, after=None, exclude_job=None):
        if exclude_job == self.evidence["job_id"]:
            raise SyncError("post-plan-source-export-required", 3)


class Target:
    targets = ["local"]
    binding = {"targets": ["local"], "branch": "main"}

    def __init__(self):
        self.sha = OLD
        self.dirty = False
        self.writes = []

    def observe(self):
        return {"github_sha": NEW,
                "targets": {"local": {"sha": self.sha, "common_dir": "common",
                                      "blocker": "dirty-worktree" if self.dirty else None}}}

    def ancestor(self, source, old):
        return old == OLD

    def stage(self, source, key, op_id):
        assert key == "local"

    def write(self, source, key, old, op_id):
        assert old == self.sha
        self.sha = source.tip
        self.writes.append(key)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.adapter = Target()
        self.store = Store()
        self.state = str(Path(self.tmp.name) / "state")
        self.op_id = "base-plan"

    def plan(self, op_id, job="plan"):
        return sync(adapter=self.adapter, source=Source(job), store=self.store,
                    op_id=op_id, plan_only=True)

    def run_apply(self, pin):
        return sync(adapter=self.adapter, source=Source("apply"), store=self.store,
                    op_id=self.op_id, plan_only=False, plan_sha256=pin)

    def actions(self, result):
        return next_actions(result, config_path="C:/config.json", op_id=self.op_id,
                            state_dir=self.state, plan_sha256=result.get("plan_sha256"))

    def test_blocked_plan_receipt_replans_under_new_op_id(self):
        self.adapter.dirty = True
        blocked = self.plan(self.op_id)
        self.assertEqual((blocked["outcome"], blocked["write_attempts"]), ("blocked", 0))
        actions = self.actions(blocked)
        self.assertEqual([row["kind"] for row in actions], ["replan"])
        action = actions[0]
        self.assertNotEqual(action["args"]["op_id"], self.op_id)
        self.assertIs(action["args"]["plan"], True)
        self.assertNotIn("plan_sha256", action["args"])
        self.assertIn("--op-id", action["instruction"])
        self.assertIn("--plan", action["instruction"])
        self.assertEqual(action["superseded_plan_sha256"], blocked["plan_sha256"])
        # The blocked op-id is final: a second plan and an apply both refuse.
        with self.assertRaisesRegex(SyncError, "operation-already-planned"):
            self.plan(self.op_id)
        with self.assertRaisesRegex(SyncError, "plan-blocked"):
            self.run_apply(blocked["plan_sha256"])
        # Executing the emitted continuation after the fix produces a plan.
        self.adapter.dirty = False
        fresh = self.plan(action["args"]["op_id"], job="replan")
        self.assertEqual((fresh["ok"], fresh["outcome"]), (True, "planned"))
        self.assertNotEqual(fresh["plan_sha256"], blocked["plan_sha256"])

    def test_plan_time_refusal_offers_new_op_id_and_existing_digest(self):
        self.adapter.dirty = True
        blocked = self.plan(self.op_id)
        with self.assertRaises(SyncError) as caught:
            self.plan(self.op_id)
        error = caught.exception
        self.assertEqual(error.code, "operation-already-planned")
        result = {"ok": False, "exit_code": error.exit_code, "outcome": "blocked",
                  "error": {"code": error.code, "details": error.details}}
        actions = self.actions(result)
        self.assertEqual([row["kind"] for row in actions], ["replan", "apply"])
        replan, existing = actions
        self.assertNotEqual(replan["args"]["op_id"], self.op_id)
        self.assertIs(replan["args"]["plan"], True)
        self.assertEqual(replan["superseded_plan_sha256"], blocked["plan_sha256"])
        self.assertEqual(existing["args"]["op_id"], self.op_id)
        self.assertEqual(existing["args"]["plan_sha256"], blocked["plan_sha256"])

    def test_completed_replay_needs_no_follow_up(self):
        digest = "a" * 64
        result = {"ok": True, "exit_code": 0, "outcome": "synced", "cached": True,
                  "plan_sha256": digest, "write_attempts": 1,
                  "steps": {"local": {"attempted": True, "verified": True}}}
        self.assertEqual(self.actions(result), [])

    def test_partial_and_unknown_keep_same_op_id_and_digest(self):
        digest = "a" * 64
        for outcome, code in (("partial", 4), ("unknown", 3)):
            with self.subTest(outcome=outcome):
                result = {"ok": False, "exit_code": code, "outcome": outcome,
                          "plan_sha256": digest, "write_attempts": 1,
                          "steps": {"local": {"attempted": True,
                                              "verified": outcome == "partial"}}}
                actions = self.actions(result)
                self.assertEqual([row["kind"] for row in actions], ["resume"])
                self.assertEqual(actions[0]["args"], {
                    "config": "C:/config.json", "op_id": self.op_id,
                    "state_dir": str(state_directory(self.state)),
                    "plan_sha256": digest})


if __name__ == "__main__":
    unittest.main()
