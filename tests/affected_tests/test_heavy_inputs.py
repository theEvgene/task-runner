"""Heavy recommendations follow the inputs of each offline command."""

import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests_heavy import HEAVY_CHECKS, heavy_check_applies


def recommendations(*paths, select_all=False):
    return {
        check["id"] for check in HEAVY_CHECKS
        if heavy_check_applies(check, list(paths), select_all)
    }


class HeavyInputTests(unittest.TestCase):
    def test_only_guard_for_unformatted_non_inputs(self):
        for path in (
            "tests/t_gitlab/test_cli.py", "scripts/t_gitlab/transfer_review_exec.py",
            "scripts/tool.ps1", "fixture.txt", "scripts/check-file-tokens.mjs",
            "scripts/t-jira-otpauth-vendor.mjs",
        ):
            with self.subTest(path=path):
                self.assertEqual(recommendations(path), {"token-guard"})

    def test_ignored_paths_with_and_without_node(self):
        ignored = ("otp-state.json", "node_modules/a.js", "__pycache__/x.json")

        def check_paths():
            for path in ignored:
                with self.subTest(path=path):
                    self.assertEqual(recommendations(path), {"token-guard"})
            self.assertEqual(recommendations(*ignored, "docs/example.json"),
                             {"token-guard", "lint-staged"})

        check_paths()
        with patch("affected_tests_heavy.subprocess.run", side_effect=FileNotFoundError):
            check_paths()

    def test_formatting_inputs(self):
        for path in (
            "docs/example.md", "scripts/example.mjs", "config.yaml", "package.json",
            ".prettierrc", ".prettierignore", ".lintstagedrc", "nested/README",
        ):
            with self.subTest(path=path):
                self.assertEqual(recommendations(path), {"token-guard", "lint-staged"})

    def test_eval_startup_and_scenario_imports(self):
        for path in (
            "scripts/t-gitlab.py", "scripts/t_gitlab/eval_reply.py",
            "scripts/t_gitlab/remediation_guard.py", "scripts/t_gitlab/mr_advisory.py",
            "scripts/operation_timings.py", "scripts/t_lan/models.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(recommendations(path), {"token-guard", "evals"})

    def test_combined_and_explicit_all_stay_offline(self):
        offline = {"token-guard", "lint-staged", "evals"}
        self.assertEqual(recommendations(), set())
        self.assertEqual(recommendations(select_all=True), offline)
        self.assertEqual(recommendations("docs/readme.md", "scripts/t_gitlab/cli.py"), offline)
