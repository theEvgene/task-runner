"""Selection and execution contracts; no full-suite fallback or lost Git paths."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import _git_changed_files, _run_suite, select_affected
from affected_tests_git import _diff_paths, _status_paths


def selected(plan):
    return {path for suite in plan["selected_suites"] for path in suite["test_files"]}


def put(root, path, text=""):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


class ExactSelectionTests(unittest.TestCase):
    def test_removed_test_does_not_expand_to_unrelated_neighbors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "tests/unit/test_keep.py", "import unittest\n")
            plan = select_affected(root, ["tests/unit/test_deleted.py"])
            self.assertEqual(plan["selected_suites"], [])

    def test_test_only_and_unconsumed_docs_select_no_neighbors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "docs/guide.md", "An explanation.\n")
            put(root, "tests/unit/test_one.py", "import unittest\n")
            put(root, "tests/unit/test_two.py", "import unittest\n")
            self.assertEqual(selected(select_affected(root, ["docs/guide.md"])), set())
            self.assertEqual(selected(select_affected(root, ["tests/unit/test_one.py"])),
                             {"tests/unit/test_one.py"})

    def test_side_effect_import_is_a_real_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "scripts/feature/runtime.mjs", "export const value = 1;\n")
            put(root, "scripts/feature/entry.mjs", "import './runtime.mjs';\n")
            put(root, "tests/feature/entry.test.mjs", "import '../../scripts/feature/entry.mjs';\n")
            put(root, "tests/feature/unrelated.test.mjs", "import assert from 'node:assert/strict';\n")
            plan = select_affected(root, ["scripts/feature/runtime.mjs"])
            self.assertEqual(selected(plan), {"tests/feature/entry.test.mjs"})

    def test_help_prose_does_not_read_linked_files_but_real_reads_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in ("docs/guide.md", "docs/runtime.md", "scripts/task.py"):
                put(root, path)
            put(root, "scripts/entry.py",
                'HELP = {"guide": "docs/guide.md", "hint": "Use scripts/task.py"}\n'
                'BOUNDARIES = {"git": "Use scripts/task.py for this operation"}\n'
                'def help(parser):\n'
                '    parser.add_argument("--config", help="See docs/guide.md")\n'
                '    return {"help": open("docs/runtime.md").read()}\n')
            put(root, "tests/unit/test_entry.py", "import entry\n")
            put(root, "tests/unit/test_docs.py", 'open("docs/guide.md").read()\n')
            self.assertEqual(selected(select_affected(root, ["docs/guide.md"])),
                             {"tests/unit/test_docs.py"})
            self.assertEqual(selected(select_affected(root, ["docs/runtime.md"])),
                             {"tests/unit/test_entry.py"})
            self.assertEqual(selected(select_affected(root, ["scripts/task.py"])), set())
            put(root, "scripts/entry.py", 'COMMAND = "python scripts/task.py --check"\n')
            self.assertEqual(selected(select_affected(root, ["scripts/task.py"])),
                             {"tests/unit/test_entry.py"})

    def test_empty_or_missing_selection_never_executes_an_entire_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "tests/unit/test_surprise.py", "raise RuntimeError('not selected')\n")
            for runner in ("python", "node"):
                for files in ([], ["tests/unit/test_missing.py"]):
                    with self.subTest(runner=runner, files=files):
                        suite = {"id": "tests/unit", "runner": runner,
                                 "target": "tests/unit", "test_files": files}
                        with mock.patch("affected_tests.subprocess.run") as run:
                            result = _run_suite(root, suite, sys.executable, "node")
                        run.assert_not_called()
                        self.assertFalse(result["passed"])
                        self.assertEqual(result["exit_code"], 2)

    def test_runner_uses_exact_python_files_after_new_neighbor_appears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("one", "two"):
                put(root, f"tests/unit/test_{name}.py", "import unittest\nclass Test(unittest.TestCase):\n"
                    f"    def test_{name}(self): self.assertTrue(True)\n")
            plan = select_affected(root, ["tests/unit/test_one.py", "tests/unit/test_two.py"])
            put(root, "tests/unit/test_surprise.py", "raise RuntimeError('not selected')\n")
            result = _run_suite(root, plan["selected_suites"][0], sys.executable, "node")
            self.assertTrue(result["passed"], result)
            self.assertIn("Ran 2 tests", result["output_tail"])
            self.assertNotIn("test_surprise", result["output_tail"])

    @unittest.skipUnless(shutil.which("node"), "Node is required for the CLI execution contract")
    def test_runner_uses_exact_node_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "tests/unit/one.test.mjs", "import test from 'node:test';\ntest('selected', () => {});\n")
            put(root, "tests/unit/surprise.test.mjs", "throw new Error('not selected');\n")
            plan = select_affected(root, ["tests/unit/one.test.mjs"])
            result = _run_suite(root, plan["selected_suites"][0], sys.executable, shutil.which("node"))
            self.assertTrue(result["passed"], result)
            self.assertIn("selected", result["output_tail"])
            self.assertNotIn("not selected", result["output_tail"])


class GitPathsTests(unittest.TestCase):
    def test_nul_records_preserve_literal_path_characters(self):
        old = 'scripts/old -> quoted "name"\n.py'
        new = 'scripts/новое имя.py'
        self.assertEqual(_diff_paths(os.fsencode(f"R100\0{old}\0{new}\0")), [old, new])
        self.assertEqual(_status_paths(os.fsencode(f"R  {new}\0{old}\0")), [old, new])
        self.assertEqual(_status_paths(os.fsencode(f"?? {old}\0")), [old])

    @unittest.skipUnless(shutil.which("git"), "Git is required for change enumeration")
    def test_real_git_range_and_staged_rename_keep_source_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.STDOUT)
            git("init", "-q")
            put(root, "scripts/old_impl.py", "VALUE = 1\n")
            put(root, "tests/unit/test_old.py", "import old_impl\n")
            put(root, "tests/unit/test_new.py", "import new_impl\n")
            put(root, "tests/unit/test_unrelated.py", "import unittest\n")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
            base = git("rev-parse", "HEAD").decode().strip()
            git("update-ref", "refs/remotes/origin/main", base)
            git("mv", "scripts/old_impl.py", "scripts/new_impl.py")
            paths = ["scripts/old_impl.py", "scripts/new_impl.py"]
            self.assertEqual(_git_changed_files(root), paths)
            self.assertEqual(selected(select_affected(root, paths)),
                             {"tests/unit/test_old.py", "tests/unit/test_new.py"})
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "rename")
            self.assertEqual(_git_changed_files(root, base, "HEAD"), paths)
            proc = subprocess.run([sys.executable, str(ROOT / "scripts/affected_tests.py"),
                                   "--root", str(root), "--base", base, "--head", "HEAD",
                                   "--dry-run", "--json"], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(selected(json.loads(proc.stdout)),
                             {"tests/unit/test_old.py", "tests/unit/test_new.py"})

    @unittest.skipUnless(shutil.which("git"), "Git is required for change enumeration")
    def test_real_git_untracked_unicode_is_not_quoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", str(root)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "--allow-empty", "-qm", "base"], check=True)
            subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
            path = "docs/описание задачи.md"
            put(root, path, "Text.\n")
            self.assertEqual(_git_changed_files(root), [path])

    def test_half_range_does_not_silently_select_worktree(self):
        proc = subprocess.run([sys.executable, str(ROOT / "scripts/affected_tests.py"),
                               "--base", "HEAD", "--dry-run", "--json"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--base and --head", proc.stderr)


if __name__ == "__main__":
    unittest.main()
