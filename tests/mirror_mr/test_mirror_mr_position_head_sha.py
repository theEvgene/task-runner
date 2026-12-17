"""Offline end-to-end regression for first-import position head_sha handling."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import FEATURE_BRANCH, Workspace, git  # noqa: E402
from test_mirror_mr_refresh import (github_comments, map_file,  # noqa: E402
                                    read_json, refresh_round, set_mr)


class PositionHeadShaRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_first_import_old_position_head_sha_stays_outdated_without_inline(self) -> None:
        old_sha = self.ws.feature
        (self.ws.lenovo / "work.txt").write_text("base\nreplacement\n",
                                                 encoding="utf-8")
        git("add", "work.txt", cwd=self.ws.lenovo)
        git("commit", "-qm", "replace anchored line", cwd=self.ws.lenovo)
        git("push", "-q", "origin", FEATURE_BRANCH, cwd=self.ws.lenovo)
        new_sha = git("rev-parse", "--verify", FEATURE_BRANCH,
                      cwd=self.ws.lenovo)
        set_mr(self.ws, source_sha=new_sha,
               discussions=[{"id": "d1", "notes": [{
                   "id": 702, "body": "old position note",
                   "position": {"head_sha": old_sha, "new_path": "work.txt",
                                "new_line": 2}}]}])
        proc, receipt, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["summary"]["outdatedCopies"], 1)
        comments = github_comments(self.ws)
        self.assertEqual(len(comments), 1)
        comment = next(iter(comments.values()))
        self.assertIsNone(comment["path"])
        self.assertIsNone(comment["line"])
        self.assertFalse(comment["is_review"])
        self.assertTrue(comment["outdated"])
        self.assertIn("Outdated mirror copy", comment["body"])
        self.assertIn("work.txt:2", comment["body"])
        entity = read_json(map_file(self.ws))["entities"][0]
        self.assertEqual(entity["anchor"]["commit_sha"], old_sha)
        self.assertEqual(entity["anchor"]["head_sha"], old_sha)
        self.assertIsNone(entity["anchor"]["post_path"])
        self.assertTrue(entity["outdated"])


if __name__ == "__main__":
    unittest.main()
