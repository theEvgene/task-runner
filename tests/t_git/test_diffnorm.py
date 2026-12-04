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


def gl(diff: str, **extra):
    item = {"old_path": "src/app.js", "new_path": "src/app.js",
            "a_mode": "100644", "b_mode": "100644", "diff": diff}
    item.update(extra)
    return [item]


class DiffNormTests(unittest.TestCase):
    def test_provider_diffs_normalize_to_one_digest(self) -> None:
        github = diffnorm.normalize(diffnorm.split_unified(GITHUB))
        gitlab = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        self.assertEqual(github["digest"], gitlab["digest"])
        self.assertEqual(github["paths"], ["src/app.js"])

    def test_rebase_line_numbers_keep_the_digest(self) -> None:
        first = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        second = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_REBASED)))
        self.assertEqual(first["digest"], second["digest"])

    def test_changed_content_changes_the_digest(self) -> None:
        same = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        different = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_DIFFERENT)))
        self.assertNotEqual(same["digest"], different["digest"])

    def test_trailing_space_changes_the_digest(self) -> None:
        same = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        spaced = diffnorm.normalize(diffnorm.gitlab_files(
            gl(GITLAB_SAME.replace("+added", "+added "))))
        self.assertNotEqual(same["digest"], spaced["digest"])

    def test_missing_final_newline_marker_is_kept(self) -> None:
        without = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        with_marker = diffnorm.normalize(diffnorm.gitlab_files(gl(
            GITLAB_SAME + "\\ No newline at end of file\n")))
        self.assertNotEqual(without["digest"], with_marker["digest"])

    def test_file_mode_change_is_significant(self) -> None:
        regular = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        executable = diffnorm.normalize(diffnorm.gitlab_files(
            gl(GITLAB_SAME, b_mode="100755")))
        self.assertNotEqual(regular["digest"], executable["digest"])

    def test_chunked_file_parts_are_reassembled(self) -> None:
        lines = GITLAB_SAME.splitlines(keepends=True)
        parts = [
            {"old_path": "src/app.js", "new_path": "src/app.js",
             "a_mode": "100644", "b_mode": "100644",
             "chunked_part": 1, "chunked_total_parts": 2,
             "diff": "".join(lines[:3])},
            {"old_path": "src/app.js", "new_path": "src/app.js",
             "a_mode": "100644", "b_mode": "100644",
             "chunked_part": 2, "chunked_total_parts": 2,
             "diff": "".join(lines[3:])},
        ]
        whole = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        rebuilt = diffnorm.normalize(diffnorm.gitlab_files(parts))
        self.assertEqual(whole["digest"], rebuilt["digest"])

    def test_incomplete_chunked_parts_are_reported(self) -> None:
        files = diffnorm.gitlab_files([
            {"old_path": "src/app.js", "new_path": "src/app.js",
             "chunked_part": 1, "chunked_total_parts": 2, "diff": "@@ -1 +1 @@\n"}])
        normalized = diffnorm.normalize(files)
        self.assertTrue(normalized["problems"])

    def test_path_is_part_of_the_digest(self) -> None:
        left = diffnorm.normalize(diffnorm.gitlab_files(gl(GITLAB_SAME)))
        right = diffnorm.normalize(diffnorm.gitlab_files(
            [{"old_path": "b", "new_path": "b", "a_mode": "100644",
              "b_mode": "100644", "diff": GITLAB_SAME}]))
        self.assertNotEqual(left["digest"], right["digest"])

    def test_empty_diff_has_no_digest(self) -> None:
        self.assertIsNone(diffnorm.normalize([])["digest"])


if __name__ == "__main__":
    unittest.main()
