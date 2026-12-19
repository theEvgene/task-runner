"""Focused JS selection contract for regex literals containing comment tokens."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402
from affected_tests_graph import _resolve_js_imports  # noqa: E402

CASE_TEST = "tests/area/case.test.mjs"
FEATURE = "scripts/feature.mjs"


class JsRegexCommentImportSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.write(FEATURE, "export {};\n")

    def write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def selected(self, path: str) -> set[str]:
        plan = select_affected(self.root, [path])
        return {
            file
            for suite in plan["selected_suites"]
            for file in suite["test_files"]
        }

    def test_regex_literal_does_not_hide_following_import(self) -> None:
        self.write(
            CASE_TEST,
            'const split = /[/*]/;\nimport "../../scripts/feature.mjs";\n',
        )
        self.write("tests/area/unrelated.test.mjs", "export {};\n")
        self.assertIn(
            FEATURE,
            _resolve_js_imports(CASE_TEST, self.root, {FEATURE, CASE_TEST}),
        )
        self.assertEqual(self.selected(FEATURE), {CASE_TEST})

    def test_regex_quote_does_not_swallow_runtime_read_and_command(self) -> None:
        self.write("docs/runtime.md", "runtime\n")
        self.write("scripts/tool.mjs", "export {};\n")
        self.write(
            CASE_TEST,
            'const re = /["]/;\n'
            'readFileSync("docs/runtime.md", "utf8");\n'
            'execSync("node scripts/tool.mjs");\n',
        )
        self.write("tests/area/unrelated.test.mjs", "export {};\n")
        self.assertEqual(self.selected("docs/runtime.md"), {CASE_TEST})
        self.assertEqual(self.selected("scripts/tool.mjs"), {CASE_TEST})

    def test_imports_in_line_and_block_comments_are_ignored(self) -> None:
        comments_test = "tests/area/comments.test.mjs"
        self.write(
            comments_test,
            '// import "../../scripts/feature.mjs";\n'
            "/*\n"
            'import "../../scripts/feature.mjs";\n'
            "*/\n"
            "export {};\n",
        )
        self.assertEqual(
            _resolve_js_imports(comments_test, self.root, {FEATURE, comments_test}),
            set(),
        )
        self.assertEqual(self.selected(FEATURE), set())


if __name__ == "__main__":
    unittest.main()
