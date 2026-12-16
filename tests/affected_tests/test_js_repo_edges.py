"""Repo-level JS doc-edge selection regression tests for affected_tests."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected


class RepoJsPathMentionTests(unittest.TestCase):
    def test_repo_exact_doc_edges(self):
        entry = "tests/lenovo_worker/test_worker_desktop_entry.py"
        cases = {
            "docs/two-host-rollout.md": {entry},
            "docs/two-host-dual-rollout.md": {entry},
            "docs/t-jira-auth.md": set(),
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                plan = select_affected(ROOT, [path])
                selected = {f for suite in plan["selected_suites"] for f in suite["test_files"]}
                self.assertEqual(selected, expected)


if __name__ == "__main__":
    unittest.main()
