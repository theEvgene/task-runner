"""Real Playwright CLI filter regression; skipped when no installed CLI/browser."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "readiness"))
import selected_playwright as pw

CONFIG = """import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './specs',
  timeout: 30000,
  retries: 0,
  workers: 1,
  reporter: [['line']],
  use: { headless: true, trace: 'off' },
  projects: [{ name: 'chromium', use: { browserName: 'chromium' } }],
});
"""

PASS_SPEC = """import { test, expect } from '@playwright/test';

test('selected spec passes', async ({ page }) => {
  await page.setContent('<h1>selected-check-ok</h1>');
  await expect(page.locator('h1')).toHaveText('selected-check-ok');
});
"""

FAIL_SPEC = """import { test, expect } from '@playwright/test';

test('unselected spec fails', async ({ page }) => {
  await page.setContent('<h1>actual-value</h1>');
  await expect(page.locator('h1')).toHaveText('deliberately-different-value');
});
"""


def find_playwright():
    """Locate an installed @playwright/test CLI without installing anything."""
    candidates = []
    configured = os.environ.get("PLAYWRIGHT_NODE_MODULES")
    if configured:
        candidates.append(Path(configured))
    candidates.extend([ROOT / "node_modules", ROOT.parent / "node_modules"])
    for modules in candidates:
        metadata = modules / "@playwright" / "test" / "package.json"
        if not metadata.is_file():
            continue
        try:
            package = json.loads(metadata.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entry = package.get("bin")
        if isinstance(entry, dict):
            entry = entry.get("playwright")
        if isinstance(entry, str) and (metadata.parent / entry).is_file():
            return modules, (metadata.parent / entry).resolve()
    return None


def installed_browser_cache():
    value = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if value and Path(value).is_absolute() and Path(value).is_dir():
        return Path(value)
    local = os.environ.get("LOCALAPPDATA")
    if local and (Path(local) / "ms-playwright").is_dir():
        return Path(local) / "ms-playwright"
    return None


def link_modules(source, destination):
    try:
        os.symlink(str(source), str(destination), target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        raise OSError("directory link unavailable")
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(destination), str(source)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or result.stdout.strip() or "junction unavailable")


def remove_link(path):
    try:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            # Windows junction: removes the link without touching its target.
            os.rmdir(path)
    except OSError:
        pass


FOUND = find_playwright() if shutil.which("node") else None
CACHE = installed_browser_cache() if FOUND else None


@unittest.skipUnless(FOUND and CACHE, "real @playwright/test CLI and browser cache required")
class RealPlaywrightFilterTests(unittest.TestCase):
    """The production argv must select one spec in a testDir holding two."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.worktree = self.root / "worktree"
        (self.worktree / "specs").mkdir(parents=True)
        (self.worktree / "playwright.config.ts").write_text(CONFIG, encoding="utf-8")
        (self.worktree / "specs" / "pass.spec.ts").write_text(PASS_SPEC, encoding="utf-8")
        (self.worktree / "specs" / "fail.spec.ts").write_text(FAIL_SPEC, encoding="utf-8")
        modules, self.cli = FOUND
        self.modules_link = self.worktree / "node_modules"
        self.addCleanup(remove_link, self.modules_link)
        try:
            link_modules(modules, self.modules_link)
        except OSError as error:
            self.skipTest(f"cannot link installed node_modules: {type(error).__name__}")
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.node = shutil.which("node")

    def test_filter_selects_only_requested_spec_with_real_cli(self):
        config = {"config": str(self.worktree / "playwright.config.ts"),
                  "filter": ["specs/pass.spec.ts"]}
        argv = pw.test_argv(self.node, str(self.cli), config, self.run_dir)
        environment = {**os.environ, "LOCALAPPDATA": str(self.profile),
                       "PLAYWRIGHT_BROWSERS_PATH": str(CACHE),
                       "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
                       "PLAYWRIGHT_JSON_OUTPUT_FILE": str(self.run_dir / "report.json")}
        result = subprocess.run(argv, cwd=self.worktree, env=environment,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=180)
        output = (result.stdout or "") + (result.stderr or "")
        self.assertEqual(result.returncode, 0, output)
        report = json.loads((self.run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((report["stats"]["expected"], report["stats"]["unexpected"]), (1, 0), output)
        self.assertIn("1 passed", output)
        self.assertNotIn("unselected spec fails", output)


if __name__ == "__main__":
    unittest.main()
