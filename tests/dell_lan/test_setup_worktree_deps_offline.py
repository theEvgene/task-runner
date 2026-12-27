"""Offline owned-cache proof through the existing worktree provisioning script.

The fixture is fully local: a real tarball built with `npm pack`, a local npm
cache seeded with `npm cache add --offline`, and the repository's own
`setup-worktree-deps.ps1`. No registry, queue, or corporate host is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "dell_env" / "setup-worktree-deps.ps1"
POWERSHELL = shutil.which("powershell") or shutil.which("powershell.exe")
NPM = shutil.which("npm")


def last_json(text: str) -> dict:
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise AssertionError(f"no JSON receipt in output: {text[-1000:]}")


@unittest.skipUnless(os.name == "nt" and POWERSHELL and NPM,
                     "Windows PowerShell and npm are required for the offline fixture")
class OfflineProvisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.seed = Path(tmp.name)
        pkg = cls.seed / "pkg"
        proj = cls.seed / "proj"
        cache = cls.seed / "npm-cache"
        for path in (pkg, proj, cache):
            path.mkdir(parents=True, exist_ok=True)
        (pkg / "package.json").write_text(
            json.dumps({"name": "fixture-pkg", "version": "1.0.0",
                        "main": "index.js"}), encoding="utf-8")
        (pkg / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        packed = subprocess.run([NPM, "pack", "--silent"], cwd=str(pkg),
                                capture_output=True, text=True, check=False)
        if packed.returncode:
            raise AssertionError(packed.stderr)
        tarball = pkg / packed.stdout.strip().splitlines()[-1].strip()
        seeded = subprocess.run([NPM, "cache", "add", str(tarball),
                                 "--cache", str(cache), "--offline"],
                                cwd=str(cls.seed), capture_output=True, text=True,
                                check=False)
        if seeded.returncode:
            raise AssertionError(seeded.stderr)
        digest = base64.b64encode(
            hashlib.sha512(tarball.read_bytes()).digest()).decode("ascii")
        (proj / "package.json").write_text(
            json.dumps({"name": "fixture", "version": "1.0.0",
                        "dependencies": {"fixture-pkg": "1.0.0"}}), encoding="utf-8")
        (proj / "package-lock.json").write_text(json.dumps({
            "name": "fixture", "version": "1.0.0", "lockfileVersion": 3,
            "requires": True,
            "packages": {
                "": {"name": "fixture", "version": "1.0.0",
                     "dependencies": {"fixture-pkg": "1.0.0"}},
                "node_modules/fixture-pkg": {
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org/fixture-pkg/-/fixture-pkg-1.0.0.tgz",
                    "integrity": f"sha512-{digest}",
                },
            },
        }), encoding="utf-8")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proj = self.root / "proj"
        self.cache = self.root / "npm-cache"
        shutil.copytree(self.seed / "proj", self.proj)
        shutil.copytree(self.seed / "npm-cache", self.cache)

    def run_script(self, *args) -> tuple[int, dict]:
        receipt = self.root / "receipt.json"
        proc = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
             str(SCRIPT), "-WorktreePath", str(self.proj),
             "-NpmCacheDir", str(self.cache), "-Receipt", str(receipt), *args],
            capture_output=True, text=True, check=False)
        self.assertTrue(receipt.is_file(), proc.stdout + proc.stderr)
        return proc.returncode, json.loads(receipt.read_text(encoding="utf-8"))

    def test_verify_offline_ci_in_a_disposable_copy(self) -> None:
        code, receipt = self.run_script("-VerifyOnly")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["verdict"], "verified")
        self.assertTrue(receipt["offline"])
        self.assertFalse(receipt["worktreeTouched"])
        self.assertFalse((self.proj / "node_modules").exists())

    def test_attach_exact_offline_cache_without_online_install(self) -> None:
        code, receipt = self.run_script("-OfflineOnly",
                                        "-CacheRoot", str(self.root / "nm-cache"))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["verdict"], "attached")
        self.assertEqual(receipt["source"], "offline-owned-cache")
        self.assertTrue((self.proj / "node_modules").exists())
        self.assertTrue((self.proj / "node_modules" / "fixture-pkg" / "package.json").is_file())

    def test_existing_empty_node_modules_is_not_certified(self) -> None:
        node_modules = self.proj / "node_modules"
        node_modules.mkdir()
        (node_modules / "keep.txt").write_text("keep\n", encoding="utf-8")
        code, receipt = self.run_script("-OfflineOnly",
                                        "-CacheRoot", str(self.root / "nm-cache"))
        self.assertNotEqual(code, 0, receipt)
        self.assertEqual(receipt["verdict"], "mismatch")
        self.assertEqual(receipt["source"], "existing")
        self.assertTrue(receipt["preserved"])
        self.assertFalse((node_modules / "fixture-pkg").exists())
        self.assertEqual((node_modules / "keep.txt").read_text(encoding="utf-8"),
                         "keep\n")

    def test_package_lock_with_a_shrinkwrap_is_refused_before_success(self) -> None:
        # npm would select the (here invalid) shrinkwrap over the valid
        # package-lock.json, so proving package-lock.json is refused before
        # any verified success can be reported.
        (self.proj / "npm-shrinkwrap.json").write_text("{invalid", encoding="utf-8")
        code, receipt = self.run_script("-VerifyOnly")
        self.assertNotEqual(code, 0, receipt)
        self.assertEqual(receipt["verdict"], "refused")
        self.assertEqual(receipt["reason"], "npm-selects-shrinkwrap")
        self.assertEqual(receipt["selectedLockfile"], "npm-shrinkwrap.json")
        self.assertFalse(receipt.get("lockfileSha256"))
        self.assertFalse((self.proj / "node_modules").exists())

    def test_selected_shrinkwrap_lock_is_proven_by_its_own_hash(self) -> None:
        # The shrinkwrap is the effective lock: it is forwarded to the
        # provisioner and verified by its own content hash with offline npm ci.
        shrinkwrap = self.proj / "npm-shrinkwrap.json"
        shrinkwrap.write_text(
            (self.proj / "package-lock.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        code, receipt = self.run_script("-VerifyOnly",
                                        "-LockfileName", "npm-shrinkwrap.json")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["verdict"], "verified")
        self.assertEqual(
            receipt["lockfileSha256"],
            hashlib.sha256(shrinkwrap.read_bytes()).hexdigest().upper())
        self.assertFalse((self.proj / "node_modules").exists())


if __name__ == "__main__":
    unittest.main()
