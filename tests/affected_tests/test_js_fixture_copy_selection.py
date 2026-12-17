"""Focused selection contracts for JavaScript fixture-copy arrays."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402

COPY_TEST = "tests/feature/copy.test.mjs"
COPY_SOURCE = (
    "for (const rel of [\n"
    '  "scripts/t-jira.mjs",\n'
    '  "skills/t-jira/SKILL.md",\n'
    "]) {\n"
    "  mkdirSync(dirname(dest), { recursive: true });\n"
    "  cpSync(join(repoRoot, rel), dest, { recursive: true });\n"
    "}\n"
)


def selected(root: Path, path: str) -> set[str]:
    plan = select_affected(root, [path])
    return {
        file
        for suite in plan["selected_suites"]
        for file in suite["test_files"]
    }


class JsFixtureCopySelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.write("scripts/t-jira.mjs", "export {};\n")
        self.write("skills/t-jira/SKILL.md", "# skill\n")
        self.write(COPY_TEST, COPY_SOURCE)

    def write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_fixture_copy_array_is_not_a_runtime_dependency(self) -> None:
        self.assertEqual(selected(self.root, "scripts/t-jira.mjs"), set())
        self.assertEqual(selected(self.root, "skills/t-jira/SKILL.md"), set())

    def test_runtime_reads_and_imports_outside_fixture_copy_still_select(self) -> None:
        for extra in (
            'readFileSync(join(repoRoot, "scripts/t-jira.mjs"), "utf8");\n',
            'import "../../scripts/t-jira.mjs";\n',
            'const runtimeFiles = ["scripts/t-jira.mjs"];\n',
        ):
            with self.subTest(extra=extra):
                self.write(COPY_TEST, COPY_SOURCE + extra)
                self.assertEqual(
                    selected(self.root, "scripts/t-jira.mjs"), {COPY_TEST}
                )

    def test_repo_jira_selection_preserves_exact_rollout_consumers(self) -> None:
        rollout = {
            Path(file).name
            for file in selected(ROOT, "scripts/t-jira.mjs")
            if file.startswith("tests/two_host_rollout/")
        }
        self.assertEqual(
            rollout,
            {
                "apply-host.test.mjs",
                "apply-host-skills.test.mjs",
                "t-jira-bridge-manifest.test.mjs",
            },
        )
        self.assertIn(
            "tests/two_host_rollout/lenovo-revision-marker.test.mjs",
            selected(ROOT, "scripts/two_host_rollout/apply-host.mjs"),
        )


if __name__ == "__main__":
    unittest.main()
