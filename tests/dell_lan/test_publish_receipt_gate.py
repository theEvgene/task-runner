"""Receipt gate: published only on ok + readback + matching head_sha.

Deterministic unit tests over the structured driver envelope. No live
Lenovo/GitLab, no queue, no network. Covers the #36 gates: ok path,
mismatch, absent/unavailable readback, and unknown staying exit 3
with a same-id reconcile (never a blind retry or a second MR).
"""

from __future__ import annotations

import sys
import unittest
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "dell_lan"
sys.path.insert(0, str(SCRIPTS))

from publish_receipt_gate import (
    classify_driver, documented_command_kind, is_published, reconcile_action,
)
import dell_readback_checks as checks
import lenovo_publish

TASK = "a" * 40
OTHER = "b" * 40


def driver(outcome="ok", stage="readback", head=TASK, schema="dell-lan-publish-result/1"):
    return {"schema": schema, "outcome": outcome, "stage": stage,
            "identity": {"head_sha": head, "mr_url": "https://x/mr/1", "iid": 1},
            "push": {"observedRemoteSha": head},
            "mr": {"url": "https://x/mr/1", "iid": 1,
                   "descriptionVerified": True,
                   "descriptionExpectedSha256": "c" * 64,
                   "descriptionObservedSha256": "c" * 64},
            "error": None}


class PublishedGateTests(unittest.TestCase):
    def test_ok_readback_match_is_published(self):
        self.assertTrue(is_published(driver(), TASK))
        verdict, code, _ = classify_driver(driver(), TASK)
        self.assertEqual((verdict, code), ("published", 0))

    def test_mismatch_is_not_success(self):
        self.assertFalse(is_published(driver(head=OTHER), TASK))
        verdict, code, reason = classify_driver(driver(head=OTHER), TASK)
        self.assertNotEqual(verdict, "published")
        self.assertEqual(code, 1)
        self.assertEqual(reason, "publication-head-mismatch")

    def test_absent_identity_with_push_proof_is_branch_published(self):
        doc = driver()
        doc["identity"] = None
        self.assertTrue(is_published(doc, TASK))
        verdict, code, _ = classify_driver(doc, TASK)
        self.assertEqual((verdict, code), ("published", 0))

    def test_wrong_stage_is_not_success(self):
        doc = driver(stage="mr")
        self.assertFalse(is_published(doc, TASK))
        verdict, code, _ = classify_driver(doc, TASK)
        self.assertNotEqual(verdict, "published")

    def test_unknown_stays_unknown_exit_3(self):
        doc = driver(outcome="unknown", stage="mr")
        doc["error"] = {"reason": "mr-write-unknown"}
        verdict, code, reason = classify_driver(doc, TASK)
        self.assertEqual((verdict, code), ("unknown", 3))
        self.assertEqual(reason, "outcome-unknown")
        action = reconcile_action(reason)
        self.assertIn("SAME job id", action)
        self.assertNotIn("new job id", action.lower().replace("then a new job id", ""))

    def test_secret_free_reasons(self):
        verdict, code, reason = classify_driver(driver(head=OTHER), TASK)
        self.assertNotIn("SECRET", reason)


class AuthenticatedCommandTests(unittest.TestCase):
    def test_driver_binds_to_actual_script_position(self):
        command = ('"C:\\Python\\python.exe" '
                   '"C:\\skill\\scripts\\lenovo_publish.py" --request "x"\n')
        self.assertEqual(documented_command_kind(
            command, r"C:\skill\scripts\lenovo_publish.py"), "publish-driver")

    def test_driver_same_basename_at_attacker_path_cannot_forge_binding(self):
        command = r'python C:\attacker\lenovo_publish.py --request x'
        self.assertIsNone(documented_command_kind(
            command, r"C:\skill\scripts\lenovo_publish.py"))

    def test_driver_name_in_argument_cannot_forge_binding(self):
        self.assertIsNone(documented_command_kind(
            'python evil.py --label lenovo_publish.py', r"C:\skill\lenovo_publish.py"))
        self.assertIsNone(documented_command_kind(
            'echo lenovo_publish.py', r"C:\skill\lenovo_publish.py"))

    def test_identity_capture_is_retired(self):
        self.assertIsNone(documented_command_kind(
            r'python C:\flow\mr_identity.py capture --url "https://example/mr/1"',
            r"C:\flow\mr_identity.py"))
        self.assertIsNone(documented_command_kind(
            'python evil.py mr_identity.py capture', r"C:\flow\mr_identity.py"))

    def test_identity_same_basename_at_attacker_path_cannot_forge_binding(self):
        command = r'python C:\attacker\mr_identity.py capture --url https://x'
        self.assertIsNone(documented_command_kind(
            command, r"C:\flow\mr_identity.py"))


class UnwrapDriverStageTests(unittest.TestCase):
    def _args(self):
        return SimpleNamespace(task_commit=TASK)

    def test_ok_outside_readback_refused(self):
        doc = driver(outcome="ok", stage="push")
        with self.assertRaises(checks.Stop) as ctx:
            checks.unwrap_driver(doc, self._args(), queue={})
        self.assertEqual(ctx.exception.reason, "publication-readback-malformed")

    def test_unknown_maps_to_exit_3(self):
        doc = driver(outcome="unknown", stage="mr")
        doc["error"] = {"reason": "mr-write-unknown"}
        with self.assertRaises(checks.Stop) as ctx:
            checks.unwrap_driver(doc, self._args(), queue={})
        self.assertEqual(ctx.exception.code, 3)
        self.assertEqual(ctx.exception.verdict, "unknown")

    def test_observed_reconcile_still_accepts_identity(self):
        doc = driver(outcome="observed", stage="reconcile")
        identity, _ = checks.unwrap_driver(doc, self._args(), queue={})
        self.assertEqual(identity["head_sha"], TASK)


class PublishDriverGateTests(unittest.TestCase):
    """Exercise the branch-only receipt gate through ``lenovo_publish.main``."""

    def _run_branch(self, push_sha: str, outcome: str = "ok"):
        request = {
            "token": "fixture-token", "authorized": ["push"],
            "reconcileOnly": False, "lenovoCheckout": ".",
            "lenovoWorktree": ".", "expectedCommit": TASK,
            "project": "sample/project", "branch": "topic",
            "targetBranch": "main", "state": "branch",
            "host": "git.example.test",
        }
        args = SimpleNamespace(request="request.json", request_sha256="a" * 64,
                               reconcile=False, flow_dir=None)
        stdout, stderr = io.StringIO(), io.StringIO()

        def _push(request, worktree, result):
            result["push"] = {"remote": "origin", "branch": "topic",
                              "localSha": TASK, "observedRemoteSha": push_sha,
                              "exitCode": 0}

        patches = (
            mock.patch.object(lenovo_publish, "parse", return_value=args),
            mock.patch.object(lenovo_publish, "validated", return_value=request),
            mock.patch.object(lenovo_publish, "load_description",
                              return_value="fixture description\n"),
            mock.patch.object(lenovo_publish, "verify_bundle", return_value={}),
            mock.patch.object(lenovo_publish, "bundle_tip", return_value=TASK),
            mock.patch.object(lenovo_publish, "import_once", return_value=Path(".")),
            mock.patch.object(lenovo_publish, "branch_preflight"),
            mock.patch.object(lenovo_publish, "verify_push_destination"),
            mock.patch.object(lenovo_publish, "push", side_effect=_push),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], patches[6], patches[7], patches[8], \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = lenovo_publish.main([])
        return code, json.loads(stdout.getvalue())

    def test_matching_branch_push_is_the_only_success(self):
        code, result = self._run_branch(TASK)
        self.assertEqual(code, 0)
        self.assertEqual((result["outcome"], result["stage"]),
                         ("ok", "readback"))

    def test_mismatched_branch_push_is_not_success(self):
        code, result = self._run_branch(OTHER)
        self.assertNotEqual(code, 0)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["error"]["reason"], "push-unknown")

    def test_retired_mr_state_is_refused(self):
        request = {
            "token": "fixture-token", "authorized": ["push", "mr"],
            "reconcileOnly": False, "lenovoCheckout": ".",
            "lenovoWorktree": ".", "expectedCommit": TASK,
            "project": "sample/project", "branch": "topic",
            "targetBranch": "main", "state": "draft",
            "host": "git.example.test",
        }
        args = SimpleNamespace(request="request.json", request_sha256="a" * 64,
                               reconcile=False, flow_dir=None)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(lenovo_publish, "parse", return_value=args), \
                mock.patch.object(lenovo_publish, "validated", return_value=request), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = lenovo_publish.main([])
        result = json.loads(stdout.getvalue())
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error"]["reason"], "retired-use-t-gitlab")


if __name__ == "__main__":
    unittest.main()
