"""Regression tests for exact PR body construction in mirror refresh."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

import dell_mirror_refresh as refresh  # noqa: E402

MR_URL = "https://gitlab.invalid/g/p/-/merge_requests/7"
SOURCE_SHA = "a" * 40
TARGET_SHA = "b" * 40
HEADER = (
    f"Mirror of {MR_URL}\n\n"
    f"Source: feature@{SOURCE_SHA}\n"
    f"Target: base@{TARGET_SHA}\n\n"
)


def state(description: str | None) -> dict:
    return {
        "mrUrl": MR_URL, "sourceBranch": "feature",
        "targetBranch": "base", "sourceSha": SOURCE_SHA,
        "targetSha": TARGET_SHA, "description": description,
    }


class RefreshDescriptionVerbatimTests(unittest.TestCase):
    def test_description_after_marker_is_preserved_verbatim(self) -> None:
        descriptions = (
            "line one  \nline two\n\n",
            "trailing hard break  \n",
            "trailing backslash break\\\n",
            "paragraph\n\n\n",
            "\n  leading blank line and spaces\n\n",
            "",
            None,
        )
        for description in descriptions:
            with self.subTest(description=description):
                expected = HEADER + (description or "")
                self.assertEqual(refresh.pr_body(state(description)),
                                 expected)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
