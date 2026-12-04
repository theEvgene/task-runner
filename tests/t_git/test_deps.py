"""Offline contract tests for the owned-cache dependency consumer."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import deps
from t_git.errors import TGitError


class Fake:
    def __init__(self, *, restore=None, verify=None):
        self.calls: list[list[str]] = []
        self.restore_result = restore or {"verdict": "ready",
                                          "tests": {"exitCode": 0}}
        self.verify_result = verify or {"verdict": "verified", "exitCode": 0,
                                        "offline": True}

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        name = next((Path(item).name for item in argv
                     if Path(item).name.endswith((".py", ".ps1"))), "")
        if name == "dell_deps_restore.py":
            return 0, json.dumps(self.restore_result), ""
        if name == "setup-worktree-deps.ps1":
            return 0, json.dumps(self.verify_result), ""
        raise AssertionError(f"unexpected: {argv}")


class NoCalls(Fake):
    def __call__(self, argv):
        raise AssertionError(f"plan must not execute: {argv}")


class DepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.worktree = self.root / "task"
        self.worktree.mkdir()
        (self.worktree / "package.json").write_text("{}", encoding="utf-8")
        (self.worktree / "package-lock.json").write_text(
            '{"lockfileVersion":3}', encoding="utf-8")
        self.cache = self.root / "npm-cache"
        self.cache.mkdir()
        self.receipt = self.root / "deps.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def config(self, **overrides):
        data = {
            "schema": "t-git-deps-config/1",
            "worktree": str(self.worktree),
            "cache_dir": str(self.cache),
            "scratch_root": str(self.root),
            "receipt": str(self.receipt),
            "lenovo": {
                "python": "C:/lenovo/python.exe",
                "driver_dir": "C:/lenovo/scripts/dell_lan",
                "npm_cache": "C:/Users/lenovo/AppData/Local/npm-cache",
                "shared": "//host/share",
                "queue": "//host/share/queue",
                "key_file": "C:/private/queue.key",
            },
        }
        data.update(overrides)
        path = self.root / "deps-config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_npm_cache_is_the_source_and_shared_path_is_explicit(self) -> None:
        argv = deps.build_restore_argv(deps.validate_config(
            json.loads(self.config().read_text(encoding="utf-8"))))
        self.assertIn("--lenovo-npm-cache", argv)
        self.assertIn("--lenovo-shared", argv)
        self.assertNotIn("--lenovo-source-dir", argv)
        self.assertEqual(argv[argv.index("--lenovo-npm-cache") + 1],
                         "C:/Users/lenovo/AppData/Local/npm-cache")

    def test_both_lenovo_sources_refuse(self) -> None:
        data = json.loads(self.config().read_text(encoding="utf-8"))
        data["lenovo"]["source_dir"] = "C:/lenovo/staged"
        path = self.root / "bad.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(TGitError) as caught:
            deps.restore(path, runner=Fake())
        self.assertEqual(caught.exception.code, "config-invalid")

    def test_restore_requires_the_offline_test_proof(self) -> None:
        runner = Fake(restore={"verdict": "ready", "tests": {"exitCode": 0}})
        payload, code = deps.restore(self.config(), runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["offlineProof"])
        self.assertTrue(payload["ok"])

    def test_failed_restore_is_not_success(self) -> None:
        runner = Fake(restore={"verdict": "integrity-mismatch",
                               "tests": {"exitCode": 1}})
        payload, code = deps.restore(self.config(), runner=runner)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload["ok"])

    def test_attach_uses_offline_owned_cache(self) -> None:
        runner = Fake(verify={"verdict": "attached", "offline": True})
        payload, code = deps.restore(
            self.config(attach={"cache_root": str(self.root / "nm-cache")}),
            runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["provisioned"]["verdict"], "attached")
        provision = runner.calls[-1]
        self.assertIn("-OfflineOnly", provision)
        self.assertIn("-NpmCacheDir", provision)

    def test_verify_only_runs_disposable_offline_ci(self) -> None:
        runner = Fake()
        payload, code = deps.restore(self.config(), runner=runner, verify_only=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["verification"]["offline"])
        self.assertIn("-VerifyOnly", runner.calls[-1])

    def test_plan_executes_nothing(self) -> None:
        payload, code = deps.restore(self.config(), runner=NoCalls(), plan=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["planned"])
        self.assertIn("--lenovo-npm-cache", payload["steps"][0]["argv"])


if __name__ == "__main__":
    unittest.main()
