"""Verify the new routes use the unchanged selector's exact file graph."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected


class NewRouteSelectionTests(unittest.TestCase):
    def test_new_route_edges_without_suite_wildcards(self):
        files = [
            "scripts/readiness/selected_playwright.py",
            "scripts/dell_env/worktree-cli.mjs",
            "scripts/dell_env/check-playwright-port.ps1",
            "tests/readiness/test_selected_playwright.py",
            "tests/readiness/test_selected_playwright_regressions.py",
            "tests/worktree-cli.test.mjs",
            "scripts/t_git/sync_base_core.py",
            "scripts/t_git/sync_base_source.py",
            "tests/t_git/test_sync_base_core.py",
            "tests/dell_lan/test_sync_base_source.py",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in files:
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, dest)
            for area in ("readiness", "t_git", "dell_lan"):
                (root / "tests" / area / "test_unrelated.py").write_text("import unittest\n", encoding="utf-8")
            def chosen(path):
                return {f for suite in select_affected(root, [path])["selected_suites"]
                        for f in suite["test_files"]}
            playwright = {"tests/readiness/test_selected_playwright.py",
                          "tests/readiness/test_selected_playwright_regressions.py"}
            self.assertEqual(chosen("scripts/readiness/selected_playwright.py"), playwright)
            self.assertEqual(chosen("scripts/dell_env/worktree-cli.mjs"),
                             playwright | {"tests/worktree-cli.test.mjs"})
            self.assertEqual(chosen("scripts/dell_env/check-playwright-port.ps1"), playwright)
            self.assertEqual(chosen("scripts/t_git/sync_base_core.py"),
                             {"tests/t_git/test_sync_base_core.py", "tests/dell_lan/test_sync_base_source.py"})
            self.assertEqual(chosen("scripts/t_git/sync_base_source.py"),
                             {"tests/dell_lan/test_sync_base_source.py"})


if __name__ == "__main__":
    unittest.main()
