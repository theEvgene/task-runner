"""Agent-facing pair next actions are executable and preserve reviewed pins."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_cli import call
from t_git.pair_core import PairError


class PairActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base, self.old, self.new = "1" * 40, "2" * 40, "3" * 40
        self.config = str(self.root / "pair.json")
        self.state = str(self.root / "state")
        self.log = str(self.root / "log.jsonl")
        self.auth = []
        self.fail_read = False
        self.writes = 0
        self.command = "sync-pair"

    def snapshot(self):
        if self.fail_read:
            raise PairError("pair_evidence_unavailable", 3)
        common = {"state": "open", "source_branch": "feature", "target_branch": "main",
                  "target_sha": self.base, "merge_sha": None,
                  "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}
        gh = {**common, "head_sha": self.new, "source_sha": self.new}
        gl = {**common, "head_sha": self.old, "source_sha": self.old}
        if self.command == "merge-pair":
            gh.update(state="merged", source_sha=None, merge_sha=self.new, target_sha=self.new)
            gl.update(head_sha=self.new, source_sha=self.new)
        return {"github": gh, "gitlab": gl}

    def make_adapter(self, *args):
        return SimpleNamespace(
            binding={"source_branch": "feature", "target_branch": "main",
                     "direction": "github-to-gitlab", "authorize": list(self.auth)},
            config={"authorize": list(self.auth)},
            observe=self.snapshot, git=SimpleNamespace(ancestor=lambda old, new: True, tree=lambda sha: self.new),
            approval=lambda snapshot: {"observed_sha": self.new,
                "blockers": [{"code": "approval_rule_unsatisfied", "required": 1}]},
            publish=self.forbid_write)

    def forbid_write(self, *args):
        self.writes += 1
        self.fail("plan/retry must not dispatch")

    def invoke(self, *flags):
        with patch("t_git.pair_adapter.PairAdapter", side_effect=self.make_adapter):
            return call([self.command, "--config", self.config, "--op-id", "pair-action",
                         "--state-dir", self.state, "--log-file", self.log, *flags],
                        self.forbid_write)

    def follow(self, action):
        self.assertEqual(action["command"], "t-git " + self.command)
        argv = [self.command, "--log-file", self.log]
        for key, value in action["args"].items():
            flag = "--" + key.replace("_", "-")
            if value is True:
                argv.append(flag)
            else:
                self.assertIsInstance(value, str)
                argv += [flag, value]
        with patch("t_git.pair_adapter.PairAdapter", side_effect=self.make_adapter):
            return call(argv, self.forbid_write)

    def test_missing_authorization_requires_new_plan(self):
        for command, required in (("sync-pair", "sync-source"), ("merge-pair", "restore-source")):
            with self.subTest(command=command):
                self.command, self.auth = command, []
                _, first = self.invoke("--plan")
                self.assertTrue(first["planned"])
                self.assertEqual(first["next_actions"][0]["kind"], "input")
                self.assertEqual(first["input"]["reason_code"], "pair_authorization_required")
                self.assertEqual(first["input"]["required_authorize"], [required])
                self.assertTrue(first["input"]["requires_new_plan"])
                next_action = first["next_actions"][0]
                self.assertTrue(next_action["args"]["plan"])
                self.assertNotIn("plan_sha256", next_action["args"])
                self.auth = [required]
                _, second = self.follow(next_action)
                self.assertEqual(second["next_actions"][0]["kind"], "apply")
                self.assertNotEqual(second["plan_sha256"], first["plan_sha256"])
                self.assertEqual(second["next_actions"][0]["args"]["plan_sha256"], second["plan_sha256"])
        self.assertEqual(self.writes, 0)
        self.assertFalse(Path(self.state).exists())

    def test_unavailable_history_offers_new_plan_even_with_a_rejected_pin(self):
        self.auth = ["sync-source"]
        actual = self.make_adapter

        def missing(*args):
            adapter = actual(*args)
            def unavailable(*unused):
                raise PairError("pair_commit_unavailable", 3)
            adapter.git.ancestor = unavailable
            return adapter

        self.make_adapter = missing
        code, first = self.invoke("--plan")
        self.assertEqual(code, 3)
        self.assertEqual(first["action"]["relation"], "unavailable")
        self.assertEqual(first["next_actions"][0]["kind"], "plan")
        code, rejected = self.invoke("--plan-sha256", first["plan_sha256"])
        self.assertEqual(code, 3)
        action = rejected["next_actions"][0]
        self.assertEqual(action["kind"], "plan")
        self.assertEqual(action["reason"], "pair_history_unavailable")
        self.assertNotIn("plan_sha256", action["args"])
        self.make_adapter = actual
        code, available = self.follow(action)
        self.assertEqual(code, 0)
        self.assertEqual(available["next_actions"][0]["kind"], "apply")
        self.assertNotEqual(first["plan_sha256"], available["plan_sha256"])
        self.assertEqual(self.writes, 0)

    def test_metadata_conflict_has_directional_digests_and_no_apply_action(self):
        self.auth = ["sync-source"]
        actual = self.snapshot

        def differing():
            snapshot = actual()
            snapshot["gitlab"]["body_sha256"] = "c" * 64
            return snapshot

        self.snapshot = differing
        code, plan = self.invoke("--plan")
        self.assertEqual(code, 4)
        self.assertEqual(plan["input"]["reason_code"], "pair_metadata_conflict")
        self.assertIn("resolve_metadata_on_providers", plan["input"]["choices"])
        self.assertEqual(plan["action"]["metadata_plan"]["fields"],
                         [{"field": "body_sha256", "expected_destination": "c" * 64,
                           "desired_source": "b" * 64}])
        action = plan["next_actions"][0]
        self.assertEqual(action["kind"], "input")
        self.assertTrue(action["args"]["plan"])
        self.assertNotIn("plan_sha256", action["args"])
        code, result = self.invoke("--plan-sha256", plan["plan_sha256"])
        self.assertEqual(code, 4)
        self.assertEqual(result["next_actions"][0]["kind"], "input")
        self.assertEqual(self.writes, 0)

    def test_observation_failure_without_pin_offers_read_only_plan(self):
        for command, auth in (("sync-pair", ["sync-source"]), ("merge-pair", ["restore-source"])):
            with self.subTest(command=command):
                self.command, self.auth = command, auth
                self.fail_read = True
                code, first = self.invoke("--plan")
                self.assertEqual(code, 3)
                action = first["next_actions"][0]
                self.assertEqual(action["kind"], "plan")
                self.assertTrue(action["args"]["plan"])
                self.assertNotIn("plan_sha256", action["args"])
                self.fail_read = False
                _, second = self.follow(action)
                self.assertTrue(second["planned"])
                self.assertEqual(second["next_actions"][0]["kind"], "apply")
        self.assertEqual(self.writes, 0)

    def test_pinned_observation_failure_offers_same_apply_resume(self):
        for command, auth in (("sync-pair", ["sync-source"]), ("merge-pair", ["restore-source"])):
            with self.subTest(command=command):
                self.command, self.auth = command, auth
                self.fail_read = False
                _, plan = self.invoke("--plan")
                pin = plan["plan_sha256"]
                self.fail_read = True
                code, first = self.invoke("--plan-sha256", pin)
                self.assertEqual(code, 3)
                action = first["next_actions"][0]
                self.assertEqual(action["kind"], "resume")
                self.assertEqual(action["args"]["plan_sha256"], pin)
                self.assertNotIn("plan", action["args"])
                self.assertEqual(self.follow(action)[0], 3)
        self.assertEqual(self.writes, 0)

    def test_verified_read_only_merge_plan_does_not_require_write_authorization(self):
        self.command = "merge-pair"
        original = self.snapshot

        def merged():
            snapshot = original()
            snapshot["gitlab"].update(state="merged", merge_sha=self.new, target_sha=self.new)
            return snapshot

        self.snapshot = merged
        code, result = self.invoke("--plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["next_actions"][0]["kind"], "apply")
        self.assertNotIn("input", result)
        self.assertEqual(self.writes, 0)


if __name__ == "__main__":
    unittest.main()
