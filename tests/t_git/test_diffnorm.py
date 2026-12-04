"""Contract tests for provider-independent patch normalization."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_git import diffnorm


GITHUB = """diff --git a/src/app.js b/src/app.js
index 1111111..2222222 100644
--- a/src/app.js
+++ b/src/app.js
@@ -1,3 +1,4 @@
 one
+added
 two
 three
"""

GITLAB_SAME = """@@ -1,3 +1,4 @@
 one
+added
 two
 three
"""

GITLAB_REBASED = """@@ -40,3 +40,4 @@
 one
+added
 two
 three
"""

GITLAB_DIFFERENT = """@@ -1,3 +1,4 @@
 one
+other
 two
 three
"""


class DiffNormTests(unittest.TestCase):
    def test_provider_diffs_normalize_to_one_digest(self) -> None:
        github = diffnorm.normalize(diffnorm.split_unified(GITHUB))
        gitlab = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "src/app.js", "new_path": "src/app.js", "diff": GITLAB_SAME}]))
        self.assertEqual(github["digest"], gitlab["digest"])
        self.assertEqual(github["paths"], ["src/app.js"])

    def test_rebase_line_numbers_keep_the_digest(self) -> None:
        first = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "x", "new_path": "x", "diff": GITLAB_SAME}]))
        second = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "x", "new_path": "x", "diff": GITLAB_REBASED}]))
        self.assertEqual(first["digest"], second["digest"])

    def test_changed_content_changes_the_digest(self) -> None:
        same = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "x", "new_path": "x", "diff": GITLAB_SAME}]))
        different = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "x", "new_path": "x", "diff": GITLAB_DIFFERENT}]))
        self.assertNotEqual(same["digest"], different["digest"])

    def test_path_is_part_of_the_digest(self) -> None:
        left = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "a", "new_path": "a", "diff": GITLAB_SAME}]))
        right = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "b", "new_path": "b", "diff": GITLAB_SAME}]))
        self.assertNotEqual(left["digest"], right["digest"])

    def test_empty_diff_has_no_digest(self) -> None:
        self.assertIsNone(diffnorm.normalize([])["digest"])


if __name__ == "__main__":
    unittest.main()
