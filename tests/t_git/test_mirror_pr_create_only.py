"""Offline regression tests for explicit create-only branch publication intent."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "dell_lan")]

import branch_push
import dell_publish_request
import dell_request
import lenovo_bundle
import t_git.deliver_steps as deliver_steps
from dell_lan_common import Stop
from t_git.deliver_config import validate_config
from t_git.errors import TGitError
from t_git.pair_rewrite import branch_delivery


class CreateOnlyDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="create-only-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.receipts = self.root / "receipts"
        self.receipts.mkdir()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.old, self.new, self.base = "1" * 40, "2" * 40, "3" * 40

    def branch_config(self, **overrides):
        config = {
            "intent": "branch", "authorize": ["import", "push"],
            "receipt_dir": str(self.receipts), "dialect": "cmd",
            "worktree": str(self.worktree), "shared": str(self.shared),
            "queue": str(self.queue), "key_file": str(self.root / "key.bin"),
            "key_format": "raw", "branch": "topic", "target_branch": "main",
            "host": "gitlab.example", "project": "group/app",
            "base": self.base, "commit": self.new,
            "selection": {"commit": self.new},
            "lenovo_skill_dir": str(self.root / "lenovo-checkout"),
            "lenovo_python": sys.executable,
            "lenovo_checkout": str(self.root / "lenovo-checkout"),
            "lenovo_worktree": str(self.root / "lenovo-worktree"),
            "bridge_dir": str(self.root / "bridge"),
        }
        config.update(overrides)
        return config

    # -- pair_rewrite.branch_delivery ------------------------------------
    def delivery(self, old):
        route = {
            "shared_dell_dir": str(self.shared), "queue_dir": str(self.queue),
            "key_file": str(self.root / "key.bin"), "key_format": "raw",
            "lenovo_python": sys.executable,
            "lenovo_checkout": str(self.root / "lenovo-checkout"),
        }
        owned = {
            "lenovo_checkout": str(self.root / "lenovo-checkout"),
            "lenovo_worktree": str(self.root / "lenovo-worktree"),
            "receipt_dir": str(self.receipts), "dialect": "cmd",
        }
        pair = {"gitlab": {"host": "gitlab.example", "project": "group/app"}}
        action = {
            "expected_old_sha": old, "desired_sha": self.new,
            "expected_target_sha": self.base, "tree_sha": "4" * 40,
            "artifact_sha256": "5" * 64, "publication_plan_sha256": "6" * 64,
            "worktree": str(self.worktree),
        }
        before = {"gitlab": {"source_branch": "topic", "target_branch": "main",
                             "target_sha": self.base}}
        return branch_delivery(route, pair, self.worktree, owned, action,
                               before, "op-child", False)

    def test_branch_delivery_marks_create_only_only_for_absent_old_head(self):
        absent = self.delivery(None)
        self.assertIs(absent["create_only"], True)
        self.assertIsNone(absent["expected_previous"])
        self.assertIsNone(absent["expected_remote_sha"])
        existing = self.delivery(self.old)
        self.assertNotIn("create_only", existing)
        self.assertEqual(existing["expected_previous"], self.old)
        self.assertEqual(existing["expected_remote_sha"], self.old)

    # -- validate_config --------------------------------------------------
    def test_validate_config_accepts_boolean_create_only_for_branch(self):
        config = validate_config(self.branch_config(create_only=True))
        self.assertIs(config["create_only"], True)
        config = validate_config(self.branch_config(create_only=False))
        self.assertIs(config["create_only"], False)

    def test_validate_config_rejects_create_only_conflicts(self):
        cases = {
            "non-bool": {"create_only": "yes"},
            "base-intent": {"intent": "base", "create_only": True},
            "transfer-intent": {"intent": "transfer", "create_only": True},
            "rewritten-history": {"history": "rewritten", "create_only": True},
            "rewrite-proof": {"rewrite": {"artifact_sha256": "a" * 64},
                              "create_only": True},
            "publish-rewrite-auth": {"authorize": ["import", "push", "publish-rewrite"],
                                     "create_only": True},
            "expected-remote": {"expected_remote_sha": self.old,
                                "create_only": True},
            "expected-previous": {"expected_previous": self.old,
                                  "create_only": True},
        }
        for name, overrides in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(TGitError) as caught:
                    validate_config(self.branch_config(**overrides))
                self.assertEqual(caught.exception.code, "config-invalid")

    # -- deliver_steps.execute_branch ------------------------------------
    def test_execute_branch_forwards_create_only_to_published_config(self):
        captured = {}

        def runner(argv):
            path = Path(argv[argv.index("--config") + 1])
            captured["config"] = json.loads(path.read_text(encoding="utf-8"))
            return 0, json.dumps({
                "outcome": "published", "jobId": "job-1",
                "branch": "topic", "sha": self.new,
            }), ""

        with patch.object(deliver_steps, "resolve_selection", return_value={
                "mode": "commit", "base": self.base, "commit": self.new,
                "branch": "topic"}):
            result = deliver_steps.execute_branch(
                self.branch_config(create_only=True), runner, "token")
        self.assertTrue(result["published"])
        self.assertIs(captured["config"]["create_only"], True)

    # -- branch_push.main -------------------------------------------------
    def _branch_push_main(self, config, *, bridge=None):
        config_path = self.root / f"config-{config.get('branch', 'topic')}.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        request_argv = []

        def fake_request(argv):
            request_argv.append(list(argv))
            req_path = self.shared / argv[argv.index("--request-name") + 1]
            req_path.write_text("{}", encoding="utf-8")
            cmd_path = Path(argv[argv.index("--command-file") + 1])
            cmd_path.write_text("fixture", encoding="utf-8")
            print(json.dumps({
                "requestSha256": hashlib.sha256(req_path.read_bytes()).hexdigest(),
                "receiptScriptPath": str(self.root / "lenovo_publish.py"),
            }))
            return 0

        @contextlib.contextmanager
        def fake_locked(_config):
            yield self.receipts / "branch-operation-fake.json", "digest", None

        def fake_observe(_bridge, _queue, _key, job_id, _request_path, _digest,
                         _timeout):
            return {"outcome": "published", "jobId": job_id,
                    "branch": config["branch"], "sha": config["commit"]}

        fake_bridge = bridge or object()
        with patch.object(sys, "argv", ["branch_push.py", "--config", str(config_path)]), \
                patch.object(branch_push, "load_bridge", return_value=fake_bridge), \
                patch.object(branch_push, "read_key", return_value=b"k" * 32), \
                patch.object(branch_push, "locked", fake_locked), \
                patch.object(branch_push, "validate_tree"), \
                patch.object(branch_push.stage_bundle, "stage"), \
                patch.object(branch_push.dell_request, "main", side_effect=fake_request), \
                patch.object(branch_push, "submit_managed"), \
                patch.object(branch_push, "observe", side_effect=fake_observe), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = branch_push.main()
        return code, json.loads(out.getvalue()), request_argv

    def test_branch_push_forwards_create_only_flag_and_binding(self):
        config = self.branch_config(receipt_dir=str(self.receipts),
                                    create_only=True)
        code, payload, requests = self._branch_push_main(config)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["outcome"], "published")
        self.assertEqual(len(requests), 1)
        self.assertIn("--create-only", requests[0])
        self.assertIn("create_only", branch_push.intent_of(config))
        self.assertNotEqual(
            hashlib.sha256(json.dumps(branch_push.intent_of(config), sort_keys=True).encode()).hexdigest(),
            hashlib.sha256(json.dumps(branch_push.intent_of(
                {k: v for k, v in config.items() if k != "create_only"}), sort_keys=True).encode()).hexdigest())

    def test_branch_push_rejects_create_only_conflicts_before_locking(self):
        cases = {
            "non-bool": {"create_only": "yes"},
            "non-branch-intent": {"create_only": True, "intent": "transfer"},
            "expected-previous": {"create_only": True, "expected_previous": self.old},
            "expected-remote": {"create_only": True, "expected_remote_sha": self.old},
            "rewritten": {"create_only": True, "history": "rewritten"},
            "rewrite": {"create_only": True, "rewrite": {"tree_sha": "a" * 40}},
            "isolated": {"create_only": True, "isolated_push": True},
        }
        for name, overrides in cases.items():
            with self.subTest(name=name):
                config_path = self.root / f"bad-{name}.json"
                config_path.write_text(json.dumps(self.branch_config(**overrides)),
                                       encoding="utf-8")
                with patch.object(sys, "argv", ["branch_push.py", "--config",
                                                str(config_path)]), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = branch_push.main()
                self.assertEqual(code, 1)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["outcome"], "refused")
                self.assertEqual(payload["reason"], "request-malformed")

    # -- dell_request / dell_publish_request -----------------------------
    def publish_argv(self, *extra, **overrides):
        values = {
            "--shared": str(self.shared), "--token": "0123456789abcdef",
            "--lenovo-skill-dir": str(self.root / "lenovo-checkout"),
            "--python": sys.executable, "--dialect": "cmd",
            "--manifest": str(self.shared / "bundle.manifest.json"),
            "--bundle": str(self.shared / "bundle.bin"),
            "--expected-base": self.base, "--expected-commit": self.new,
            "--branch": "topic", "--target-branch": "main",
            "--host": "gitlab.example", "--project": "group/app",
            "--state": "branch", "--authorize": "import,push",
            "--lenovo-checkout": str(self.root / "lenovo-checkout"),
            "--lenovo-worktree": str(self.root / "lenovo-worktree"),
            "--request-name": "publish-request.json",
            "--command-file": str(self.root / "command.txt"),
        }
        values.update(overrides)
        argv = ["publish"]
        for name, value in values.items():
            if value is not None:
                argv += [name, value]
        return argv + list(extra)

    def publish_args(self, *extra, **overrides):
        return dell_request.build_parser().parse_args(self.publish_argv(*extra, **overrides))

    def test_publish_request_create_only_defaults_and_reexport(self):
        self.assertIs(dell_request.publish_request,
                      dell_publish_request.publish_request)
        ordinary = dell_request.publish_request(self.publish_args(
            **{"--expected-remote-sha": self.old}))
        self.assertNotIn("createOnly", ordinary)
        self.assertEqual(ordinary["expectedRemoteSha"], self.old)
        created = dell_request.publish_request(self.publish_args("--create-only"))
        self.assertIs(created["createOnly"], True)
        self.assertIsNone(created["expectedRemoteSha"])
        self.assertIsNone(created["expectedPreviousCommit"])
        normalized = dell_request.publish_request(self.publish_args(
            "--create-only", **{"--expected-previous": self.new}))
        self.assertIs(normalized["createOnly"], True)
        self.assertIsNone(normalized["expectedPreviousCommit"])

    def test_publish_request_create_only_rejects_conflicts(self):
        proof = ["--history", "rewritten", "--authorize",
                 "import,push,publish-rewrite",
                 "--rewrite-artifact-sha256", "a" * 64,
                 "--rewrite-plan-sha256", "b" * 64,
                 "--rewrite-old-sha", self.old,
                 "--rewrite-base-sha", self.base,
                 "--rewrite-tree-sha", "c" * 40]
        cases = {
            "remote": (["--create-only"], {"--expected-remote-sha": self.old}),
            "previous": (["--create-only"], {"--expected-previous": self.old}),
            "isolated": (["--create-only", "--isolated-push"], {}),
            "rewritten": (["--create-only", *proof], {}),
        }
        for name, (extra, overrides) in cases.items():
            with self.subTest(name=name):
                args = self.publish_args(*extra, **overrides)
                with self.assertRaises(Stop) as caught:
                    dell_publish_request.publish_request(args)
                self.assertEqual(caught.exception.code, 2)

    # -- lenovo_bundle.validated -----------------------------------------
    def validated_request(self, **overrides):
        request = {
            "schema": "dell-lan-publish-request/1",
            "token": "0123456789abcdef",
            "shared": str(self.shared),
            "manifest": str(self.shared / "bundle.manifest.json"),
            "bundle": str(self.shared / "bundle.bin"),
            "expectedBaseSha": self.base,
            "expectedPreviousCommit": None, "expectedRemoteSha": None,
            "history": "fast-forward", "state": "branch",
            "branch": "topic", "targetBranch": "main",
            "expectedCommit": self.new, "authorized": ["import", "push"],
            "createOnly": True,
        }
        request.update(overrides)
        path = self.root / f"request-{id(request)}.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_lenovo_bundle_accepts_valid_create_only_and_rejects_conflicts(self):
        path, digest = self.validated_request()
        result = lenovo_bundle.validated(path, digest, False)
        self.assertIs(result["createOnly"], True)
        ordinary_path, ordinary_digest = self.validated_request(
            createOnly=False, expectedRemoteSha=self.old,
            expectedPreviousCommit=self.old)
        ordinary = lenovo_bundle.validated(ordinary_path, ordinary_digest, False)
        self.assertIs(ordinary["createOnly"], False)
        self.assertEqual(ordinary["expectedRemoteSha"], self.old)

        cases = {
            "non-bool": {"createOnly": "yes"},
            "transfer-schema": {"schema": "dell-lan-transfer-request/1"},
            "state": {"state": "ready"},
            "remote-lease": {"expectedRemoteSha": self.old},
            "previous-lease": {"expectedPreviousCommit": self.old},
            "history": {"history": "rewritten"},
            "isolated": {"isolatedPush": True},
        }
        for name, overrides in cases.items():
            with self.subTest(name=name):
                bad_path, bad_digest = self.validated_request(**overrides)
                with self.assertRaises(Stop) as caught:
                    lenovo_bundle.validated(bad_path, bad_digest, False)
                self.assertEqual(caught.exception.reason, "request-malformed")


if __name__ == "__main__":
    unittest.main()
