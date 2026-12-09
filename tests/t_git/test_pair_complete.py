"""Offline native completion contracts: real Git trees, provider/store doubles."""

import copy
import hashlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.pair_complete import candidate, complete, gitlab_gate
from t_git.pair_contract import PairError, digest


class Store:
    def __init__(self):
        self.records = {}

    def operation_lock(self, op_id):
        return nullcontext()

    def get_operation(self, op_id):
        return copy.deepcopy(self.records.get(op_id))

    def upsert_operation(self, op_id, fields):
        self.records.setdefault(op_id, {}).update(copy.deepcopy(fields))


class Git:
    def __init__(self, path):
        self.path = path

    def run(self, *args, allowed=(0,)):
        proc = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True)
        if proc.returncode not in allowed:
            raise AssertionError((args, proc.stderr))
        return proc

    def commit(self, value, message):
        (self.path / "file").write_text(value, encoding="utf-8")
        self.run("add", "file")
        self.run("commit", "-qm", message)
        return self.run("rev-parse", "HEAD").stdout.decode().strip()

    def ancestor(self, old, new):
        return self.run("merge-base", "--is-ancestor", old, new, allowed=(0, 1)).returncode == 0

    def tree(self, sha):
        return self.run("rev-parse", f"{sha}^{{tree}}").stdout.decode().strip()


class CompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.git = Git(Path(cls.tmp.name))
        cls.git.run("init", "-q", "-b", "main")
        cls.git.run("config", "user.name", "fixture")
        cls.git.run("config", "user.email", "fixture@example.invalid")
        cls.base = cls.git.commit("base", "base")
        cls.git.commit("intermediate", "first")
        cls.head = cls.git.commit("change", "feature")
        cls.git.run("checkout", "-qb", "github-merge", cls.base)
        cls.gh_merge = cls.git.commit("change", "github squash")
        cls.git.run("checkout", "-qb", "gitlab-merge", cls.base)
        cls.gl_merge = cls.git.commit("change", "gitlab squash")
        cls.git.run("checkout", "-qb", "other", cls.base)
        cls.other = cls.git.commit("other", "independent change")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.store = Store()
        self.writes = []
        self.reads = 0
        self.gate = "ready"
        self.lost_response = False
        self.lose_readback = False
        self.fail_next_read = False
        self.keep_open = False
        self.retention_lost = False
        self.refuse_merge = False
        self.refuse_reason = "pair_merge_gates_changed"
        self.refuse_patch = {}
        self.configure("github")

    def configure(self, source):
        self.destination = "gitlab" if source == "github" else "github"
        self.binding = {"authorize": ["complete-merge"] + (
            ["restore-source"] if self.destination == "gitlab" else [])}
        self.rows = {}
        for side, merge in (("github", self.gh_merge), ("gitlab", self.gl_merge)):
            merged = side == source
            self.rows[side] = {"url": f"https://{side}.example/pair", "number": 1,
                "project": "owner/project", "state": "merged" if merged else "open",
                "source_branch": "feature", "target_branch": "main", "head_sha": self.head,
                "source_sha": None if merged else self.head, "target_sha": merge if merged else self.base,
                "merge_sha": merge if merged else None, "title_sha256": "a" * 64,
                "body_sha256": "b" * 64, "draft": False}

    def observe(self):
        self.reads += 1
        if self.fail_next_read:
            self.fail_next_read = False
            raise PairError("fixture_read_unavailable", 3)
        return copy.deepcopy(self.rows)

    def completion_gate(self, snapshot, destination):
        self.assertEqual(destination, self.destination)
        return {"status": self.gate, "reason": "required_approval_missing" if self.gate == "waiting_approval"
                else "fixture_" + self.gate, "codes": []}

    def retain_original(self, snapshot, child, store):
        if not store.get_operation(child):
            store.upsert_operation(child, {"attempted": True})
            self.writes.append(("retain", child))
            if self.retention_lost:
                raise TimeoutError()
            self.rows["github"]["source_sha"] = self.head

    def submit_merge(self, action, snapshot, child, reserve):
        destination = action["destination"]
        row = snapshot[destination]
        # Mirror the real adapter: the exact child identity is persisted with
        # the reservation, and a refusal repeats it with the not-started flag.
        identity = {"child_op_id": child, "destination": destination, "mr_url": row["url"],
                    "expected_head_sha": row["head_sha"], "expected_target_sha": row["target_sha"],
                    "pair_state_sha256": "c" * 64}
        identity["identity_sha256"] = digest(dict(identity))
        reserve(dict(identity))
        if self.refuse_merge:
            self.writes.append(("refused", child))
            refused = {**identity, "outcome": "refused", "state": "not_started",
                       "reason": self.refuse_reason, "job_id": None, "mutation_attempted": False}
            refused.update(self.refuse_patch)
            return refused
        self.writes.append(("merge", child, action["destination"]))
        if not self.keep_open:
            merge = self.gl_merge if self.destination == "gitlab" else self.gh_merge
            self.rows[self.destination].update(state="merged", merge_sha=merge, target_sha=merge)
        if self.lose_readback:
            self.fail_next_read = True
        if self.lost_response:
            raise TimeoutError()
        return {"outcome": "sent", "job_id": "fixture-job"}

    def plan(self):
        result = complete(self, "pair-op", True, None, self.store)
        self.assertFalse(self.writes)
        self.assertFalse(self.store.records)
        return result

    def apply(self, plan):
        return complete(self, "pair-op", False, plan["plan_sha256"], self.store)

    def test_native_completion_both_directions_and_cached_result(self):
        for source in ("github", "gitlab"):
            with self.subTest(source=source):
                self.setUp()
                self.configure(source)
                plan = self.plan()
                self.assertTrue(plan["action"]["candidate"])
                self.assertFalse(plan["merge_completed"])
                result = self.apply(plan)
                self.assertTrue(result["merge_completed"], result)
                self.assertEqual(result["proof"]["reason"], "merged_trees_equal")
                self.assertEqual(len(self.writes), 1)
                self.assertEqual(result["merge_child"]["job_id"], "fixture-job")
                self.assertTrue(self.apply(plan)["cached"])
                self.assertEqual(len(self.writes), 1)

    def test_missing_approval_then_same_operation_rechecks_gates(self):
        self.gate = "waiting_approval"
        plan = self.plan()
        result = self.apply(plan)
        self.assertEqual(result["outcome"], "blocked")
        self.assertTrue(result["source_preserved"])
        self.assertEqual(self.rows["github"]["source_sha"], self.head)
        self.assertEqual(len(self.writes), 1)
        self.gate = "blocked"
        self.assertEqual(self.apply(plan)["outcome"], "blocked")
        self.assertEqual(len(self.writes), 1)
        self.gate = "ready"
        final = self.apply(plan)
        self.assertTrue(final["merge_completed"], final)
        self.assertEqual([item[0] for item in self.writes], ["retain", "merge"])
        self.assertEqual(final["retention_child_op_id"], result["retention_child_op_id"])

    def test_lost_retention_response_is_reconciled_without_new_create(self):
        self.gate = "waiting_approval"
        self.retention_lost = True
        plan = self.plan()
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        self.gate = "ready"
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        self.assertEqual(len(self.writes), 1)
        self.rows["github"]["source_sha"] = self.head
        self.assertTrue(self.apply(plan)["merge_completed"])
        self.assertEqual(len(self.writes), 2)

    def test_lost_merge_response_readback_and_no_duplicate(self):
        self.lost_response = True
        self.lose_readback = True
        plan = self.plan()
        result = self.apply(plan)
        self.assertEqual(result["outcome"], "unknown")
        self.assertIsNotNone(result["merge_child_op_id"])
        final = self.apply(plan)
        self.assertTrue(final["merge_completed"], final)
        self.assertEqual(final["merge_child_op_id"], result["merge_child_op_id"])
        self.assertEqual(len(self.writes), 1)

    def test_unknown_open_destination_never_resubmits(self):
        self.keep_open = True
        plan = self.plan()
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        self.assertEqual(len(self.writes), 1)

    def test_pre_upgrade_reservation_reports_original_child_id(self):
        self.keep_open = True
        plan = self.plan()
        self.assertEqual(self.apply(plan)["outcome"], "unknown")
        record = self.store.records["pair-op"]
        for field in ("merge_attempt", "merge_child", "merge_release"):
            record.pop(field, None)

        result = self.apply(plan)
        old_child = "pair-merge-" + hashlib.sha256(b"pair-op").hexdigest()[:32]
        self.assertEqual(result["merge_child_op_id"], old_child)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(len(self.writes), 1)

    def test_name_conflict_tree_conflict_and_independent_base_refuse(self):
        for field, sha, reason in (("source_sha", self.other, "source_branch_name_conflict"),
                                   ("target_sha", self.other, "pair_merge_base_conflict")):
            with self.subTest(field=field):
                self.configure("github")
                self.rows["github" if field == "source_sha" else "gitlab"][field] = sha
                plan = self.plan()
                self.assertEqual(plan["action"]["reason"], reason)
                self.assertFalse(self.apply(plan)["ok"])
                self.assertEqual(self.writes, [])
                self.store = Store()
        self.configure("github")
        self.rows["github"].update(merge_sha=self.other, target_sha=self.other)
        self.assertEqual(candidate(self.rows, self.git)["reason"], "pair_merge_tree_conflict")

    def test_stale_plan_and_unauthorized_apply_do_not_write(self):
        self.binding["authorize"] = []
        plan = self.plan()
        with self.assertRaisesRegex(PairError, "pair_merge_authorization_required"):
            self.apply(plan)
        self.configure("github")
        plan = self.plan()
        self.rows["gitlab"]["title_sha256"] = "c" * 64
        with self.assertRaisesRegex(PairError, "pair_plan_stale"):
            self.apply(plan)
        self.assertEqual(self.writes, [])

    def test_post_merge_tree_or_completed_source_drift_never_succeeds(self):
        for drift in ("source", "destination"):
            with self.subTest(drift=drift):
                self.setUp()
                self.keep_open = True
                plan = self.plan()
                self.assertEqual(self.apply(plan)["outcome"], "unknown")
                self.rows["gitlab"].update(state="merged", merge_sha=self.gl_merge, target_sha=self.gl_merge)
                if drift == "source":
                    self.rows["github"]["title_sha256"] = "c" * 64
                else:
                    self.rows["gitlab"].update(merge_sha=self.other, target_sha=self.other)
                self.assertEqual(self.apply(plan)["outcome"], "unknown")
                self.assertEqual(len(self.writes), 1)

    def test_pre_submit_refusal_releases_once_and_resumes_with_new_child(self):
        self.configure("github")
        self.refuse_merge = True
        plan = self.plan()
        first = self.apply(plan)
        self.assertEqual(first["outcome"], "blocked")
        self.assertTrue(first["merge_not_started"])
        self.assertFalse(first["mutation_attempted"])
        self.assertIsNone(first["merge_child_op_id"])
        self.assertEqual(first["merge_attempt"], 1)
        self.assertEqual(first["merge_release"]["reason"], "pair_merge_gates_changed")
        record = self.store.get_operation("pair-op")
        self.assertFalse(record["merge_reserved"])
        self.assertEqual(record["merge_attempt"], 1)
        self.refuse_merge = False
        final = self.apply(plan)
        self.assertTrue(final["merge_completed"], final)
        self.assertEqual([item[0] for item in self.writes], ["refused", "merge"])
        self.assertNotEqual(self.writes[0][1], self.writes[1][1])
        # A refused child record is terminal, so the retry carries a new ID.
        self.assertNotEqual(final["merge_child_op_id"], self.writes[0][1])

    def test_persisted_refusal_releases_on_resume_without_duplicate_write(self):
        self.configure("github")
        self.refuse_merge = True
        self.refuse_reason = "pair_merge_snapshot_changed"
        plan = self.plan()
        self.assertEqual(self.apply(plan)["outcome"], "blocked")
        # Simulate a crash that persisted the child refusal but not the release.
        self.store.records["pair-op"].update(merge_reserved=True, merge_attempt=0, merge_release=None)
        self.refuse_merge = False
        result = self.apply(plan)
        self.assertTrue(result["merge_completed"], result)
        self.assertEqual([item[0] for item in self.writes], ["refused", "merge"])
        self.assertEqual(self.store.get_operation("pair-op")["merge_attempt"], 1)

    def test_unproven_refusal_stays_unknown_and_never_resubmits(self):
        for field, value in (("reason", "pair_merge_outcome_unknown"), ("mutation_attempted", True),
                             ("child_op_id", "pair-merge-other"), ("expected_head_sha", self.other),
                             ("expected_target_sha", self.other), ("identity_sha256", "d" * 64),
                             ("state", "attempted"), ("outcome", "unknown")):
            with self.subTest(field=field):
                self.setUp()
                self.configure("github")
                self.refuse_merge = True
                self.refuse_patch = {field: value}
                plan = self.plan()
                result = self.apply(plan)
                self.assertEqual(result["outcome"], "unknown")
                self.assertTrue(result["mutation_attempted"])
                self.assertIsNone(result["merge_release"])
                self.assertEqual(self.apply(plan)["outcome"], "unknown")
                self.assertEqual([item[0] for item in self.writes], ["refused"])

    def test_merge_attempts_are_bounded(self):
        self.configure("github")
        self.refuse_merge = True
        plan = self.plan()
        for _ in range(8):
            self.assertEqual(self.apply(plan)["outcome"], "blocked")
        final = self.apply(plan)
        self.assertEqual(final["outcome"], "blocked")
        self.assertEqual(final["action"]["reason"], "pair_merge_attempt_limit")
        self.assertEqual(len(self.writes), 8)

    def test_gitlab_gate_requires_exact_strict_evidence(self):
        row = self.rows["gitlab"]
        approval = {"command": "remediation-overview", "mr_url": row["url"],
                    "expected_sha": self.head, "observed_sha": self.head, "ok": True,
                    "ready": True, "blockers": [], "evidence": {
                        "head_sha": {"expected": self.head, "observed": self.head, "after_read": self.head},
                        "state": "opened", "draft": False,
                        "approvals": {"approvers": ["reviewer"], "required_rules": [{"satisfied": True}]},
                        "ci": {"mode": "strict_profile", "gate": {"verdict": "passed"}},
                        "discussions": {"complete": True, "summary": {"has_unresolved": False}},
                        "native_mergeability": {"mergeable": True}}}
        self.assertEqual(gitlab_gate(self.rows, approval)["status"], "ready")
        for key in ("ci", "discussions", "native_mergeability", "approvals", "head_sha"):
            malformed = copy.deepcopy(approval)
            del malformed["evidence"][key]
            self.assertEqual(gitlab_gate(self.rows, malformed)["status"], "blocked")
        approval["ready"] = False
        approval["evidence"]["approvals"]["required_rules"][0]["satisfied"] = False
        self.assertEqual(gitlab_gate(self.rows, approval)["status"], "waiting_approval")
        approval["observed_sha"] = self.other
        self.assertEqual(gitlab_gate(self.rows, approval)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
