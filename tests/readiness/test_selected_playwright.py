"""Offline Node/Playwright fixture; the Windows port check is a subprocess double."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "readiness"))
import selected_playwright as pw


def git_head(git, repo):
    return subprocess.check_output([git, "-C", repo, "rev-parse", "HEAD"], text=True).strip()


@unittest.skipUnless(shutil.which("node") and shutil.which("git"), "Node and Git required")
class PlaywrightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "base"], check=True)
        self.revision = git_head("git", str(self.worktree))
        self.profile = self.root / "profile"
        self.cache = self.profile / "ms-playwright"
        self.cache.mkdir(parents=True)
        (self.cache / "browser").write_text("fixture")
        self.modules = self.worktree / "node_modules"
        self.package("@playwright/test", {"version": "1.50.0", "bin": {"playwright": "cli.cjs"}})
        self.package("playwright", {"version": "1.50.0", "main": "index.cjs", "engines": {"node": ">=18"}})
        self.package("playwright-core", {"version": "1.50.0"})
        (self.modules / "playwright" / "index.cjs").write_text('''
const fs = require('fs'), path = require('path');
module.exports = {chromium: {
  executablePath: () => path.join(process.env.PLAYWRIGHT_BROWSERS_PATH, 'browser'),
  launch: async () => {
    if (!fs.existsSync(path.join(process.env.PLAYWRIGHT_BROWSERS_PATH,'browser'))) throw Error('missing');
    if (process.env.LOCALAPPDATA === process.env.FIXTURE_PROFILE) throw Error('not isolated');
    return {close: async () => {}};
  }
}};
''')
        (self.modules / "@playwright/test/cli.cjs").write_text('''
if (process.argv[2] === '--version') {console.log('Version 1.50.0'); process.exit(0);}
if (process.argv[2] !== 'test' || process.env.LOCALAPPDATA === process.env.FIXTURE_PROFILE) process.exit(99);
if (!require('fs').existsSync(require('path').join(process.env.PLAYWRIGHT_BROWSERS_PATH,'browser'))) process.exit(98);
console.log(JSON.stringify(process.argv.slice(2)));
require('fs').writeFileSync(process.env.PLAYWRIGHT_JSON_OUTPUT_FILE, JSON.stringify({stats:{expected:1,unexpected:0,flaky:0,skipped:0}}));
process.exit(Number(process.env.FIXTURE_EXIT || 0));
''')
        self.config = self.worktree / "playwright.config.ts"
        self.config.write_text("// fixture")
        self.raw = {"schema": pw.SCHEMA, "worktree": str(self.worktree), "config": str(self.config),
                    "filter": ["tests/a.spec.ts"], "revision": self.revision,
                    "runDir": str(self.root / "run"), "browsers": ["chromium"]}

    def package(self, name, metadata):
        folder = self.modules / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps(metadata), encoding="utf-8")

    def preflight(self, desc):
        observed = git_head("git", desc["check"]["cwd"])
        ok = observed == desc["check"]["expectedRevision"]
        return {"state": "confirmed" if ok else "refused", "reason": "confirmed" if ok else "revision-stale", "observed": observed}

    def run_fixture(self, *, exit_code=0, guard_error=None):
        env = {"LOCALAPPDATA": str(self.profile), "FIXTURE_PROFILE": str(self.profile), "FIXTURE_EXIT": str(exit_code)}
        with patch.dict(os.environ, env), patch.object(pw, "guard", side_effect=guard_error) as guard:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            result, code = pw.run_playwright(self.raw, preflight=self.preflight, git_head=git_head)
        self.assertEqual(json.loads(Path(result["receiptPath"]).read_text()), result)
        self.assertTrue(Path(result["logPath"]).is_file())
        return result, code, guard.call_count

    def test_isolated_success(self):
        result, code, guards = self.run_fixture()
        self.assertEqual((result["state"], code, guards), ("passed", 0, 2))
        self.assertEqual(result["cachePath"], str(self.cache))
        self.assertEqual(result["command"][1], str(self.modules / "@playwright/test/cli.cjs"))
        self.assertEqual(result["command"][-2:], ["--", "tests/a.spec.ts"])
        self.assertEqual(result["counts"]["expected"], 1)

    def test_nonzero_exit_is_retained(self):
        result, code, _ = self.run_fixture(exit_code=7)
        self.assertEqual((result["state"], result["exitCode"], code), ("failed", 7, 7))

    def test_missing_cli(self):
        (self.modules / "@playwright/test/cli.cjs").unlink()
        result, code, _ = self.run_fixture()
        self.assertEqual((result["state"], result["reason"], result["exitCode"], code), ("not-started", "cli-missing", None, 1))

    def test_missing_browser(self):
        (self.cache / "browser").unlink()
        result, _, _ = self.run_fixture()
        self.assertEqual(result["reason"], "browser-unavailable")
        self.assertIsNone(result["command"])

    def test_incompatible_package(self):
        self.package("playwright-core", {"version": "1.51.0"})
        result, _, _ = self.run_fixture()
        self.assertEqual(result["reason"], "version-mismatch")

    def test_relative_cache_refused(self):
        self.raw["cache"] = "relative"
        result, _, guards = self.run_fixture()
        self.assertEqual((result["reason"], guards), ("browser-cache-unavailable", 0))

    def test_port_blocked_before_launch(self):
        result, _, guards = self.run_fixture(guard_error=pw.NotStarted("port-blocked"))
        self.assertEqual((result["state"], result["reason"], guards), ("not-started", "port-blocked", 1))

    def test_revision_stale(self):
        self.raw["revision"] = "f" * 40
        result, _, guards = self.run_fixture()
        self.assertEqual((result["reason"], guards), ("revision-stale", 0))

    def test_guard_output_must_bind_worktree_and_port(self):
        config = pw.descriptor(self.raw)
        with patch.object(pw, "PORT_GUARD", self.config), patch.object(pw.shutil, "which", return_value="powershell.exe"):
            for path, status, code, expected in [(str(self.worktree), "free", 0, None),
                                                   (str(self.root), "free", 0, "port-guard-unverified"),
                                                   (str(self.worktree), "blocked", 2, "port-blocked")]:
                report = json.dumps({"status": status, "worktreePath": path, "port": config["port"]})
                with patch.object(pw, "probe", return_value=subprocess.CompletedProcess([], code, report, "")):
                    if expected is None:
                        pw.guard(config, {})
                    else:
                        with self.assertRaisesRegex(pw.NotStarted, expected):
                            pw.guard(config, {})


if __name__ == "__main__":
    unittest.main()
