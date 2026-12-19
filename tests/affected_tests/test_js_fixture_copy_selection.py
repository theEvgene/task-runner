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
REVISION_MARKER_TEST = "tests/two_host_rollout/lenovo-revision-marker.test.mjs"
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

    def test_fixture_copy_followed_by_content_read_is_a_dependency(self) -> None:
        content_used = COPY_SOURCE.replace(
            "\n}\n",
            '\n  assert.equal(readFileSync(dest, "utf8"), expected);\n}\n',
        )
        self.write(COPY_TEST, content_used)
        self.assertEqual(selected(self.root, "scripts/t-jira.mjs"), {COPY_TEST})
        self.assertEqual(selected(self.root, "skills/t-jira/SKILL.md"), {COPY_TEST})
        (self.root / "scripts/t-jira.mjs").unlink()
        self.assertEqual(selected(self.root, "scripts/t-jira.mjs"), {COPY_TEST})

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
                "lenovo-revision-marker.test.mjs",
                "t-jira-bridge-manifest.test.mjs",
            },
        )
        self.assertIn(
            REVISION_MARKER_TEST,
            selected(ROOT, "scripts/two_host_rollout/apply-host.mjs"),
        )

    def test_deleted_jira_launcher_still_selects_revision_marker_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / REVISION_MARKER_TEST
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(COPY_SOURCE, encoding="utf-8")
            self.assertEqual(selected(root, "scripts/t-jira.mjs"), {REVISION_MARKER_TEST})

    def test_revision_marker_keeps_launcher_transitive_imports_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, content in (
                ("scripts/t-jira.mjs", 'import "./t-jira-session.mjs";\n'),
                ("scripts/t-jira-session.mjs", "export {};\n"),
                (REVISION_MARKER_TEST, COPY_SOURCE),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            self.assertEqual(selected(root, "scripts/t-jira.mjs"), {REVISION_MARKER_TEST})
            self.assertEqual(selected(root, "scripts/t-jira-session.mjs"), set())

    def test_revision_marker_vendor_change_and_deletion(self) -> None:
        vendor = "scripts/t-jira-otpauth-vendor.mjs"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, content in (
                (vendor, 'import "./t-jira-session.mjs";\n'),
                ("scripts/t-jira-session.mjs", "export {};\n"),
                (REVISION_MARKER_TEST, (ROOT / REVISION_MARKER_TEST).read_text(encoding="utf-8")),
            ):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            self.assertEqual(selected(root, vendor), {REVISION_MARKER_TEST})
            self.assertEqual(selected(root, "scripts/t-jira-session.mjs"), set())
            (root / vendor).unlink()
            self.assertEqual(selected(root, vendor), {REVISION_MARKER_TEST})


if __name__ == "__main__":
    unittest.main()
