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
    def __init__(self, *, restore=None, verify=None, write_receipt=True,
                 receipt_tests=None):
        self.calls: list[list[str]] = []
        self.restore_result = restore or {"schema": "dell-deps-restore/1",
                                          "verdict": "ready"}
        self.verify_result = verify or {"verdict": "verified", "exitCode": 0,
                                        "offline": True}
        self.write_receipt = write_receipt
        self.receipt_tests = receipt_tests or {"ran": True, "exitCode": 0}

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        name = next((Path(item).name for item in argv
                     if Path(item).name.endswith((".py", ".ps1"))), "")
        if name == "dell_deps_restore.py":
            receipt = Path(argv[argv.index("--receipt") + 1])
            project = argv[argv.index("--project") + 1]
            if self.write_receipt:
                receipt.parent.mkdir(parents=True, exist_ok=True)
                receipt.write_text(json.dumps({
                    "schema": "dell-deps-restore/1",
                    "verdict": self.restore_result.get("verdict"),
                    "project": project, "lockUnchanged": True,
                    "projectUntouched": True,
                    "npmArgv": ["npm", "ci", "--offline", "--no-audit"],
                    "tests": self.receipt_tests,
                }), encoding="utf-8")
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

    def test_restore_reads_offline_proof_from_the_bound_receipt(self) -> None:
        runner = Fake()
        payload, code = deps.restore(self.config(), runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["offlineProof"])
        self.assertTrue(payload["ok"])
        # The driver prints only schema/verdict; proof and tests come from the
        # receipt written by this invocation.
        self.assertNotIn("tests", payload["restore"])
        self.assertEqual(payload["testsVerdict"], {"ran": True, "exitCode": 0})
        self.assertEqual(payload["receiptEvidence"]["verdict"], "ready")

    def test_tests_skipped_still_proves_the_offline_install(self) -> None:
        runner = Fake(restore={"schema": "dell-deps-restore/1",
                               "verdict": "ready-tests-skipped"},
                      receipt_tests={"ran": False, "reason": "not needed"})
        payload, code = deps.restore(self.config(skip_tests=True,
                                                 skip_tests_reason="offline"),
                                     runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["offlineProof"])
        self.assertEqual(payload["testsVerdict"], {"ran": False, "exitCode": None})

    def test_missing_receipt_is_not_success(self) -> None:
        with self.assertRaises(TGitError) as caught:
            deps.restore(self.config(), runner=Fake(write_receipt=False))
        self.assertEqual(caught.exception.code, "deps-receipt-unbound")
        self.assertEqual(caught.exception.exit_code, 3)

    def test_failed_restore_is_not_success(self) -> None:
        runner = Fake(restore={"schema": "dell-deps-restore/1",
                               "verdict": "integrity-mismatch"},
                      receipt_tests={"ran": False, "exitCode": None})
        payload, code = deps.restore(self.config(), runner=runner)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["offlineProof"])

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
        self.assertIn("-LockfileName", runner.calls[-1])
        self.assertEqual(
            runner.calls[-1][runner.calls[-1].index("-LockfileName") + 1],
            "package-lock.json")

    def test_selected_shrinkwrap_lock_is_forwarded_to_the_provisioner(self) -> None:
        (self.worktree / "npm-shrinkwrap.json").write_text(
            '{"lockfileVersion":3}', encoding="utf-8")
        runner = Fake()
        payload, code = deps.restore(self.config(lockfile="npm-shrinkwrap.json"),
                                     runner=runner, verify_only=True)
        self.assertEqual(code, 0, payload)
        provision = runner.calls[-1]
        self.assertEqual(provision[provision.index("-LockfileName") + 1],
                         "npm-shrinkwrap.json")

    def test_shrinkwrap_precedence_conflict_is_refused_before_any_success(self) -> None:
        # npm selects npm-shrinkwrap.json over package-lock.json when both
        # exist, so a package-lock.json verification would prove the wrong
        # effective lock: refuse before running anything.
        (self.worktree / "npm-shrinkwrap.json").write_text(
            '{"lockfileVersion":3}', encoding="utf-8")
        runner = Fake()
        with self.assertRaises(TGitError) as caught:
            deps.restore(self.config(), runner=runner, verify_only=True)
        self.assertEqual(caught.exception.code, "lockfile-precedence-conflict")
        self.assertEqual(caught.exception.exit_code, 2)
        self.assertEqual(runner.calls, [])

    def test_unsupported_lockfile_name_is_refused(self) -> None:
        runner = Fake()
        with self.assertRaises(TGitError) as caught:
            deps.restore(self.config(lockfile="npm-shrinkwrap.json.bak"),
                         runner=runner)
        self.assertEqual(caught.exception.code, "config-invalid")
        self.assertEqual(runner.calls, [])

    def test_plan_executes_nothing(self) -> None:
        payload, code = deps.restore(self.config(), runner=NoCalls(), plan=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["planned"])
        self.assertIn("--lenovo-npm-cache", payload["steps"][0]["argv"])


if __name__ == "__main__":
    unittest.main()
