"""Pair parent + real Dell branch driver, with local Git and synthetic queue."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "dell_lan")]

import branch_push
import dell_managed_submit
from dell_lan_common import Stop
from t_git.pair_adapter import PairAdapter
from t_git.pair_core import GitEvidence, child_operation_id, sync
from t_gitlab.state import StateStore
from test_pair_core import GitFixture


class PairBranchDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "worktree"
        self.repo.mkdir()
        self.raw = GitFixture(self.repo)
        self.raw.run("init", "-q", "-b", "feature")
        self.raw.run("config", "user.name", "fixture")
        self.raw.run("config", "user.email", "fixture@example.invalid")
        self.base = self.raw.commit("base")
        self.old = self.raw.commit("old")
        self.new = self.raw.commit("new")
        self.raw.run("update-ref", "refs/remotes/origin/main", self.base)
        self.store = StateStore(self.root / "state")
        self.receipts = self.root / "receipts"
        self.share = self.root / "shared"
        self.share.mkdir()
        self.queue = self.share / "queue"
        self.queue.mkdir()
        self.sends = []
        self.driver_calls = 0
        self.staged = 0
        self.lose_response = False
        self.update_remote = True
        self.managed_refusal = False
        self.wrong_refusal = False
        self.incomplete_refusal = False

        def row(sha):
            return {"state": "open", "head_sha": sha, "source_sha": sha,
                    "target_sha": self.base, "merge_sha": None,
                    "source_branch": "feature", "target_branch": "main",
                    "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}

        self.snapshot = {"github": row(self.new), "gitlab": row(self.old)}
        self.binding = {"direction": "github-to-gitlab", "source_branch": "feature",
                        "target_branch": "main", "authorize": ["sync-source"]}
        self.adapter = PairAdapter.__new__(PairAdapter)
        self.adapter.repo = self.repo
        self.adapter.config = {"delivery": {
            "lenovo_checkout": str(self.root / "lenovo-repo"),
            "lenovo_worktree": str(self.root / "lenovo-worktree"),
            "receipt_dir": str(self.receipts), "dialect": "powershell"}}
        self.adapter.route = {"shared_dell_dir": str(self.share), "queue_dir": str(self.queue),
            "key_file": str(self.root / "key"), "key_format": "raw",
            "lenovo_python": sys.executable, "lenovo_checkout": str(ROOT)}
        self.adapter.pair = {"gitlab": {"host": "gitlab.example", "project": "team/app"}}
        self.adapter.check_inputs = lambda: None
        self.adapter.observe = lambda: copy.deepcopy(self.snapshot)
        self.adapter.git = GitEvidence(self.raw)
        self.adapter.runner = self.runner

        bridge = SimpleNamespace(BridgeError=RuntimeError, submit_job=self.submit)
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(branch_push, "load_bridge", return_value=bridge))
        patches.enter_context(patch.object(branch_push, "read_key", return_value=b"x" * 32))
        patches.enter_context(patch.object(branch_push.stage_bundle, "stage", side_effect=self.stage))
        patches.enter_context(patch.object(branch_push.dell_request, "main", side_effect=self.request))
        patches.enter_context(patch.object(branch_push, "observe", side_effect=self.observe_job))
        patches.enter_context(patch.object(dell_managed_submit, "load_request", side_effect=self.load_request))
        patches.enter_context(patch.object(dell_managed_submit, "revisions", return_value={}))
        patches.enter_context(patch.object(dell_managed_submit, "claims_for", return_value=[]))
        patches.enter_context(patch.object(dell_managed_submit, "working_directory", return_value=str(self.root)))
        patches.enter_context(patch.object(dell_managed_submit, "bind_command"))
        patches.enter_context(patch.object(dell_managed_submit, "_proof", return_value={}))

    def stage(self, args):
        self.staged += 1

    def request(self, argv):
        request = self.share / argv[argv.index("--request-name") + 1]
        request.write_text(json.dumps({"schema": "fixture"}), encoding="utf-8")
        command = Path(argv[argv.index("--command-file") + 1])
        command.write_text("fixture command", encoding="utf-8")
        print(json.dumps({"requestSha256": hashlib.sha256(request.read_bytes()).hexdigest(),
                          "receiptScriptPath": str(self.root / "lenovo_publish.py")}))
        return 0

    def load_request(self, path, digest):
        if self.managed_refusal:
            raise Stop("request-mismatch")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        return json.loads(path.read_text(encoding="utf-8")), digest

    def submit(self, *args, **kwargs):
        # Actual managed-submit hook must have run before queue publication.
        records = list(self.receipts.glob("branch-operation-*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text(encoding="utf-8"))
        self.assertEqual(record["phase"], "submitting")
        self.assertEqual(record["jobId"], kwargs["job_id"])
        parent = self.store.get_operation("pair-branch")
        self.assertFalse(parent["attempted"])
        self.assertTrue(parent["dispatch_pending"])
        self.sends.append(kwargs["job_id"])
        if self.update_remote:
            self.snapshot["gitlab"].update(head_sha=self.new, source_sha=self.new)
        return kwargs["job_id"]

    def observe_job(self, bridge, queue, key, job_id, request_path, digest, timeout):
        if not self.update_remote:
            raise branch_push.TerminalUnknown("outcome-unknown")
        return {"outcome": "published", "jobId": job_id, "branch": "feature", "sha": self.new}

    def runner(self, argv):
        if Path(argv[1]).name == "branch_push.py":
            self.driver_calls += 1
            if self.incomplete_refusal:
                return 1, json.dumps({"outcome": "refused", "reason": "worktree-dirty",
                    "candidates": [], "operationId": child_operation_id("pair-branch"),
                    "dispatchState": "not_started"}), ""
            if self.wrong_refusal:
                return 1, json.dumps({"outcome": "refused", "reason": "worktree-dirty",
                    "jobId": None, "candidates": [], "resubmit": None,
                    "operationId": "another-child", "dispatchState": "not_started"}), ""
            with patch.object(sys, "argv", list(argv[1:])), redirect_stdout(io.StringIO()) as out:
                code = branch_push.main()
            if self.lose_response:
                raise TimeoutError("fixture lost driver response")
            return code, out.getvalue(), ""
        self.assertEqual(argv[0], "git")
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        return proc.returncode, proc.stdout, proc.stderr

    def invoke(self, plan=False, pin=None):
        return sync(binding=self.binding, op_id="pair-branch", plan_sha256=pin, plan_only=plan,
                    observe=self.adapter.observe, git=self.adapter.git, publish=self.adapter.publish,
                    store=self.store)

    def retry_refusal(self, reason, repair):
        pin = self.invoke(plan=True)["plan_sha256"]
        first = self.invoke(pin=pin)
        self.assertEqual(first["error"]["code"], reason, first)
        self.assertEqual(first["outcome"], "blocked")
        self.assertFalse(first["mutation_attempted"])
        parent = self.store.get_operation("pair-branch")
        self.assertFalse(parent["attempted"])
        self.assertFalse(parent["dispatch_pending"])
        self.assertEqual(self.sends, [])
        self.assertEqual(self.driver_calls, 1)
        repair()
        second = self.invoke(pin=pin)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["outcome"], "synced")
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.driver_calls, 2)
        self.assertTrue(self.store.get_operation("pair-branch")["attempted"])
        self.assertTrue(self.invoke(pin=pin)["cached"])
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.driver_calls, 2)

    def test_commit_mismatch_retries_same_operation(self):
        self.raw.run("reset", "--hard", self.old)
        self.retry_refusal("commit-mismatch", lambda: self.raw.run("reset", "--hard", self.new))

    def test_dirty_worktree_retries_same_operation(self):
        path = self.repo / "dirty.txt"
        path.write_text("fixture", encoding="utf-8")
        self.retry_refusal("worktree-dirty", path.unlink)

    def test_base_mismatch_retries_same_operation(self):
        self.raw.run("update-ref", "refs/remotes/origin/main", self.old)
        self.retry_refusal("base-mismatch",
                           lambda: self.raw.run("update-ref", "refs/remotes/origin/main", self.base))

    def test_managed_preflight_retries_prepared_job(self):
        self.managed_refusal = True
        prepared = []

        def repair():
            record = json.loads(next(self.receipts.glob("branch-operation-*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["phase"], "prepared")
            prepared.append(record["jobId"])
            self.managed_refusal = False

        self.retry_refusal("request-mismatch", repair)
        self.assertEqual(self.sends, prepared)
        self.assertEqual(self.staged, 1)

    def test_lost_response_never_relaunches_child(self):
        pin = self.invoke(plan=True)["plan_sha256"]
        self.lose_response = True
        self.update_remote = False
        first = self.invoke(pin=pin)
        self.assertEqual(first["outcome"], "unknown")
        self.assertTrue(first["dispatch_pending"])
        self.assertEqual(len(self.sends), 1)
        self.lose_response = False
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(self.driver_calls, 1)
        self.snapshot["gitlab"].update(head_sha=self.new, source_sha=self.new)
        self.assertTrue(self.invoke(pin=pin)["ok"])
        self.assertEqual(len(self.sends), 1)

    def test_unbound_no_dispatch_receipt_is_not_proof(self):
        self.wrong_refusal = True
        pin = self.invoke(plan=True)["plan_sha256"]
        first = self.invoke(pin=pin)
        self.assertEqual(first["outcome"], "unknown")
        self.assertTrue(first["dispatch_pending"])
        self.wrong_refusal = False
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(self.driver_calls, 1)
        self.assertEqual(self.sends, [])

    def test_incomplete_no_dispatch_receipt_is_not_proof(self):
        self.incomplete_refusal = True
        pin = self.invoke(plan=True)["plan_sha256"]
        first = self.invoke(pin=pin)
        self.assertEqual(first["outcome"], "unknown")
        self.assertTrue(first["dispatch_pending"])
        self.incomplete_refusal = False
        self.assertEqual(self.invoke(pin=pin)["outcome"], "unknown")
        self.assertEqual(self.driver_calls, 1)
        self.assertEqual(self.sends, [])


if __name__ == "__main__":
    unittest.main()
