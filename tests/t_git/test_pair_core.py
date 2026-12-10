"""Offline contracts: real Git objects plus provider/journal test doubles."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.errors import TGitError
from t_git.pair_core import (GitEvidence, PairError, assess, check_pair, digest,
                             github_push_args, merge_assessment, prove_merged, sync)


class GitFixture:
    def __init__(self, path):
        self.path = path

    def run(self, *args, allowed=(0,)):
        proc = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, check=False)
        if proc.returncode not in allowed:
            raise AssertionError((args, proc.stderr))
        return proc.returncode, proc.stdout

    def text(self, *args):
        return self.run(*args)[1].decode().strip()

    def commit(self, content):
        (self.path / "file.txt").write_text(content, encoding="utf-8")
        self.run("add", "file.txt")
        self.run("commit", "-qm", content)
        return self.text("rev-parse", "HEAD")


class StoreDouble:
    def __init__(self):
        self.records = {}

    def operation_lock(self, op_id):
        return nullcontext()

    def get_operation(self, op_id):
        return copy.deepcopy(self.records.get(op_id))

    def upsert_operation(self, op_id, fields):
        self.records.setdefault(op_id, {}).update(copy.deepcopy(fields))


class PairCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls.tmp.name)
        cls.raw_git = GitFixture(cls.repo)
        cls.raw_git.run("init", "-q", "-b", "main")
        cls.raw_git.run("config", "user.name", "fixture")
        cls.raw_git.run("config", "user.email", "fixture@example.invalid")
        cls.base = cls.raw_git.commit("base")
        cls.old = cls.raw_git.commit("old")
        cls.new = cls.raw_git.commit("new")
        cls.raw_git.run("checkout", "-qb", "other", cls.base)
        cls.other = cls.raw_git.commit("other")
        cls.raw_git.run("checkout", "-qb", "squash", cls.base)
        cls.squash = cls.raw_git.commit("new")
        cls.git = GitEvidence(cls.raw_git)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.store = StoreDouble()
        self.writes = []
        self.reads = 0
        self.binding = {"source_branch": "feature", "target_branch": "main",
                        "direction": "github-to-gitlab", "authorize": ["sync-source"]}
        self.snapshot = {"github": self.row(self.new), "gitlab": self.row(self.old)}

    def row(self, head, state="open", merge=None, target=None):
        return {"state": state, "head_sha": head, "source_sha": head if state == "open" else None,
                "target_sha": target or self.base, "merge_sha": merge, "source_branch": "feature",
                "target_branch": "main", "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}

    def observe(self):
        self.reads += 1
        return copy.deepcopy(self.snapshot)

    def publish(self, action, before, op_id, mark_attempted):
        # The orchestration reserves the original ID at dispatch, not preflight.
        self.assertFalse(self.store.get_operation(op_id)["attempted"])
        mark_attempted()
        self.assertTrue(self.store.get_operation(op_id)["attempted"])
        self.writes.append((action["destination"], action["expected_old_sha"], action["desired_sha"]))
        side = self.snapshot[action["destination"]]
        side.update(head_sha=action["desired_sha"], source_sha=action["desired_sha"])
        return {"outcome": "sent", "job_id": "fixture-job"}

    def invoke(self, *, plan=False, pin=None, publish=None, observe=None, op="pair-test"):
        return sync(binding=self.binding, op_id=op, plan_sha256=pin, plan_only=plan,
                    observe=observe or self.observe, git=self.git, publish=publish or self.publish,
                    store=self.store)

    def test_both_directions_fast_forward_and_readback(self):
        for direction in ("github-to-gitlab", "gitlab-to-github"):
            with self.subTest(direction=direction):
                self.setUp()
                self.binding["direction"] = direction
                if direction == "gitlab-to-github":
                    self.snapshot = {"github": self.row(self.old), "gitlab": self.row(self.new)}
                plan = self.invoke(plan=True)
                self.assertEqual(self.writes, [])
                self.assertEqual(self.store.records, {})
                self.assertEqual(plan["action"]["relation"], "fast-forward")
                result = self.invoke(pin=plan["plan_sha256"])
                self.assertTrue(result["ok"])
                self.assertEqual(len(self.writes), 1)
                self.assertTrue(self.invoke(pin=plan["plan_sha256"])["cached"])
                self.assertEqual(len(self.writes), 1)

    def test_exact_lease_with_real_bare_remote(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "local"
            remote = Path(directory) / "remote.git"
            subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(self.repo), str(repo)], check=True)
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
            raw = GitFixture(repo)
            raw.run("remote", "add", "mirror", str(remote))
            raw.run("push", "mirror", f"{self.old}:refs/heads/feature")
            raw.run(*github_push_args("mirror", "feature", self.old, self.new))
            observed = raw.text("ls-remote", "mirror", "refs/heads/feature")
            self.assertEqual(observed.split()[0], self.new)
            # Even an authorized previous plan must not replace a ref moved by
            # another actor after the read. The lease is checked by Git itself.
            code, _ = raw.run(*github_push_args("mirror", "feature", self.old, self.other), allowed=(1,))
            self.assertEqual(code, 1)
            self.assertEqual(raw.text("ls-remote", "mirror", "refs/heads/feature").split()[0], self.new)

    def test_equal_heads_no_write(self):
        self.snapshot["gitlab"] = self.row(self.new)
        plan = self.invoke(plan=True)
        self.assertTrue(self.invoke(pin=plan["plan_sha256"])["ok"])
        self.assertEqual(self.writes, [])

    def test_divergence_and_reverse_direction_do_not_authorize(self):
        for head, relation in ((self.other, "diverged"), (self.squash, "patch-equivalent"), (self.new, "reverse-fast-forward")):
            with self.subTest(relation=relation, head=head):
                self.snapshot["github"] = self.row(self.old if head == self.new else self.new)
                self.snapshot["gitlab"] = self.row(head)
                plan = self.invoke(plan=True)
                self.assertEqual(plan["action"]["relation"], relation)
                self.assertIn("pair_history_conflict", plan["action"]["blockers"])
                if relation == "patch-equivalent":
                    self.assertEqual(plan["action"]["history_evidence"]["patch_equivalence"], "proven")
                self.assertFalse(self.invoke(pin=plan["plan_sha256"])["ok"])
                self.assertEqual(self.writes, [])

    def test_metadata_conflicts_block_before_branch_push(self):
        for key, value in (("title_sha256", "c" * 64), ("body_sha256", "d" * 64), ("draft", True)):
            with self.subTest(field=key):
                self.snapshot["gitlab"] = self.row(self.old)
                self.snapshot["gitlab"][key] = value
                plan = self.invoke(plan=True)
                self.assertEqual(plan["action"]["changed_fields"], [key])
                self.assertIn("pair_metadata_conflict", plan["action"]["blockers"])
                self.assertEqual(plan["action"]["metadata_plan"], {
                    "status": "blocked", "reason_code": "pair_metadata_write_unproven",
                    "fields": [{"field": key, "expected_destination": value,
                                "desired_source": self.snapshot["github"][key]}]})
                self.assertFalse(self.invoke(pin=plan["plan_sha256"])["ok"])
                self.assertEqual(self.writes, [])

    def test_unavailable_history_preserves_snapshots_and_requires_new_plan(self):
        real_git = self.git
        for error in (PairError("pair_shallow_history", 3),
                      TGitError("stack-git-refused", "local object missing", exit_code=1)):
            with self.subTest(reason=error.code):
                def unavailable(*args):
                    raise error
                self.git = SimpleNamespace(ancestor=unavailable)
                plan = self.invoke(plan=True)
                self.assertEqual(plan["exit_code"], 3)
                self.assertEqual(plan["action"]["relation"], "unavailable")
                self.assertEqual(plan["action"]["history_evidence"]["reason_code"], error.code)
                self.assertEqual(plan["snapshot"], self.snapshot)
                self.assertEqual(self.invoke(pin=plan["plan_sha256"])["exit_code"], 3)
                self.assertEqual(self.store.records, {})
                self.assertEqual(self.writes, [])
                self.git = real_git
                with self.assertRaisesRegex(PairError, "pair_plan_stale"):
                    self.invoke(pin=plan["plan_sha256"])
                self.assertEqual(self.writes, [])
        self.assertTrue(self.invoke(pin=self.invoke(plan=True)["plan_sha256"])["ok"])
        self.assertEqual(len(self.writes), 1)

    def test_stale_plan_refuses_before_mutation(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        self.snapshot["gitlab"] = self.row(self.new)
        with self.assertRaises(PairError) as error:
            self.invoke(pin=pin)
        self.assertEqual(error.exception.code, "pair_plan_stale")
        self.assertEqual(self.writes, [])

    def test_drift_between_plan_check_and_publish_refuses(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        calls = 0
        def observe():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.snapshot["github"]["draft"] = True
            return self.observe()
        with self.assertRaises(PairError) as error:
            self.invoke(pin=pin, observe=observe)
        self.assertEqual(error.exception.code, "pair_plan_stale")
        self.assertEqual(self.writes, [])

    def test_missing_authorization_and_reused_op_id(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        self.binding["authorize"] = []
        with self.assertRaises(PairError):
            self.invoke(pin=pin)
        self.binding["authorize"] = ["sync-source"]
        self.assertTrue(self.invoke(pin=pin)["ok"])
        self.binding["direction"] = "gitlab-to-github"
        with self.assertRaises(PairError) as error:
            self.invoke(pin=pin)
        self.assertEqual(error.exception.code, "operation_request_conflict")
        self.assertEqual(len(self.writes), 1)

    def test_unknown_never_dispatches_again_then_readback_completes(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        def lost(action, before, op_id, mark_attempted):
            mark_attempted()
            self.writes.append("unknown")
            raise TimeoutError()
        self.assertEqual(self.invoke(pin=pin, publish=lost)["outcome"], "unknown")
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(self.writes, ["unknown"])
        self.snapshot["gitlab"] = self.row(self.new)
        self.assertTrue(self.invoke(pin=pin)["ok"])
        self.assertEqual(self.writes, ["unknown"])

    def test_pre_dispatch_refusal_can_retry_same_pin_and_op(self):
        pin = self.invoke(plan=True)["plan_sha256"]

        def refused(action, before, op_id, mark_attempted):
            self.assertFalse(self.store.get_operation(op_id)["attempted"])
            raise PairError("github_push_destination_unproven")

        blocked = self.invoke(pin=pin, publish=refused)
        self.assertEqual(blocked["error"]["code"], "github_push_destination_unproven")
        self.assertEqual(blocked["outcome"], "blocked")
        self.assertFalse(blocked["mutation_attempted"])
        self.assertFalse(self.store.get_operation("pair-test")["attempted"])
        self.assertEqual(self.writes, [])
        self.assertTrue(self.invoke(pin=pin)["ok"])
        self.assertEqual(len(self.writes), 1)

    def test_typed_error_after_dispatch_still_requires_readback(self):
        pin = self.invoke(plan=True)["plan_sha256"]

        def lost(action, before, op_id, mark_attempted):
            mark_attempted()
            self.writes.append("sent")
            raise PairError("github_push_destination_unproven")

        self.assertEqual(self.invoke(pin=pin, publish=lost)["outcome"], "unknown")
        self.assertTrue(self.store.get_operation("pair-test")["attempted"])
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(self.writes, ["sent"])

    def test_post_write_field_drift_never_reports_success(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        def change(*args):
            self.publish(*args)
            self.snapshot["gitlab"]["draft"] = True
        result = self.invoke(pin=pin, publish=change)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(len(self.writes), 1)

    def test_merge_squash_tree_equivalence_and_mismatch(self):
        snapshot = {"github": self.row(self.new, "merged", self.new, self.new),
                    "gitlab": self.row(self.new, "merged", self.squash, self.squash)}
        self.assertNotEqual(self.new, self.squash)
        self.assertTrue(prove_merged(snapshot, self.git)["verified"])
        snapshot["gitlab"] = self.row(self.new, "merged", self.other, self.other)
        self.assertFalse(prove_merged(snapshot, self.git)["verified"])
        snapshot["gitlab"] = self.row(self.new, "merged", self.squash, self.other)
        self.assertEqual(prove_merged(snapshot, self.git)["reason"], "merged_commit_not_on_target")

    def test_missing_required_approval_preserves_original_not_merge_head(self):
        snapshot = {"github": self.row(self.new, "merged", self.squash, self.squash),
                    "gitlab": self.row(self.new)}
        result = merge_assessment(snapshot, self.git, {"observed_sha": self.new,
                    "blockers": [{"code": "approval_rule_unsatisfied", "required": 1}]})
        self.assertTrue(result["restore_source"])
        self.assertEqual(result["original_head_sha"], self.new)
        self.assertFalse(result["verified"])
        for blockers in ([{"code": "approval_evidence_incomplete"}], [],
                         [{"code": "approval_rule_unsatisfied", "required": 0}]):
            self.assertFalse(merge_assessment(snapshot, self.git, {"observed_sha": self.new,
                             "blockers": blockers})["restore_source"])

    def test_ref_identity_and_live_head_mismatch(self):
        self.snapshot["gitlab"]["source_sha"] = self.new
        with self.assertRaises(PairError) as error:
            check_pair(self.snapshot, source_branch="feature", target_branch="main")
        self.assertEqual(error.exception.code, "pair_head_drift")
        self.snapshot["gitlab"]["source_sha"] = self.old
        with self.assertRaises(PairError):
            check_pair(self.snapshot, source_branch="different", target_branch="main")


if __name__ == "__main__":
    unittest.main()
