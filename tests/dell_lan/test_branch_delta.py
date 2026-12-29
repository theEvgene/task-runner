import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/dell_lan"))
import branch_push
import lenovo_bundle as receiver
import stage_bundle
from dell_lan_common import Stop, git, git_ok


class BranchDelta(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src, self.dst, self.share = (self.root / p for p in ("src", "dst", "share"))
        self.share.mkdir()
        for repo in (self.src, self.dst):
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
        git(self.src, "config", "user.name", "Fixture")
        git(self.src, "config", "user.email", "fixture@example.org")
        (self.src / "history.bin").write_bytes(random.Random(4).randbytes(1024 * 1024))
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "base")
        self.base = git(self.src, "rev-parse", "HEAD")
        git(self.src, "update-ref", "refs/remotes/origin/main", self.base)
        git(self.src, "switch", "-qc", "topic")
        for value in ("one", "two"):
            (self.src / "task").write_text(value)
            git(self.src, "add", "task")
            git(self.src, "commit", "-qm", value)
        self.tip = git(self.src, "rev-parse", "HEAD")
        self.args = stage_bundle.parse([
            "--worktree", str(self.src), "--shared", str(self.share),
            "--bundle-name", "task.bundle", "--manifest-name", "task.json",
            "--expected-tip", self.tip, "--receipt", str(self.root / "receipt.json")])

    def test_slow_share_small_budget_and_real_import(self):
        original = stage_bundle.sha256_file_and_size

        def slow_read(path):
            self.assertLess(path.stat().st_size, 4096)
            time.sleep(0.02)
            return original(path)

        with patch.object(stage_bundle, "sha256_file_and_size", slow_read):
            branch_push.stage_branch(dict(base=self.base), self.args)
        request = dict(bundle=str(self.share / "task.bundle"), manifest=str(self.share / "task.json"),
                       authorized=["import"], expectedCommit=self.tip, expectedBaseSha=self.base,
                       branch="topic", token="fixture", lenovoCheckout=str(self.dst),
                       lenovoWorktree=str(self.root / "task"))
        bundle = receiver.verify_bundle(request, {})
        tip = receiver.bundle_tip(self.dst, bundle)
        self.assertFalse(git_ok(self.dst, "bundle", "verify", str(bundle))[0])
        with self.assertRaises(Stop) as caught:
            receiver.import_once(request, bundle, tip, {})
        self.assertEqual(caught.exception.reason, "base-mismatch")
        git(self.dst, "fetch", "-q", str(self.src), "main:refs/remotes/origin/main")
        worktree = receiver.import_once(request, bundle, tip, {})
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), self.tip)
        self.assertEqual((worktree / "task").read_text(), "two")
        data = bundle.read_bytes()
        bundle.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(Stop) as caught:
            receiver.verify_bundle(request, {})
        self.assertEqual(caught.exception.reason, "artifact-mismatch")

    def test_shallow_receiver_has_only_merge_first_parent(self):
        git(self.dst, "fetch", "-q", "--depth=1", str(self.src),
            "topic:refs/remotes/origin/topic")
        self.assertEqual(git(self.dst, "rev-parse", "origin/topic"), self.tip)
        self.assertFalse(git_ok(self.dst, "cat-file", "-e", self.base)[0])
        git(self.src, "switch", "-qc", "other", self.base)
        git(self.src, "commit", "--allow-empty", "-qm", "side")
        git(self.src, "switch", "-q", "topic")
        git(self.src, "merge", "-q", "--no-edit", "other")
        self.args.expected_tip = git(self.src, "rev-parse", "HEAD")
        branch_push.stage_branch(dict(base=self.tip), self.args)
        bundle = self.share / "task.bundle"
        git(self.dst, "fetch", "-q", str(bundle), "HEAD:refs/tmp/test")
        self.assertEqual(git(self.dst, "rev-parse", "refs/tmp/test"), self.args.expected_tip)

    def test_drift_interruption_and_equal_tip(self):
        config = dict(worktree=str(self.src), branch="topic", target_branch="main",
                      commit=self.tip, base=self.base)
        branch_push.validate_tree(config)
        git(self.src, "update-ref", "refs/remotes/origin/main", self.tip)
        with self.assertRaises(Stop) as caught:
            branch_push.validate_tree(config)
        self.assertEqual(caught.exception.reason, "base-mismatch")
        self.args.expected_tip = git(self.src, "rev-parse", "HEAD~1")
        with self.assertRaises(Stop) as caught:
            stage_bundle.stage(self.args, exclude_base=self.base)
        self.assertEqual(caught.exception.reason, "bundle-tip-mismatch")
        self.args.expected_tip = self.tip
        with patch.object(stage_bundle, "_write_json_temp", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                stage_bundle.stage(self.args, exclude_base=self.base)
        self.assertEqual(list(self.share.iterdir()), [])
        self.assertFalse(self.args.receipt.exists())
        stage_bundle.stage(self.args, exclude_base=self.tip)
        git(self.dst, "bundle", "verify", str(self.share / "task.bundle"))


class FullBundleRoutes(unittest.TestCase):
    def test_isolated_and_rewritten_keep_default_staging(self):
        for config in (dict(isolated_push=True), dict(history="rewritten")):
            with self.subTest(config=config), patch.object(stage_bundle, "stage") as stage:
                args = object()
                branch_push.stage_branch(config, args)
                stage.assert_called_once_with(args)
