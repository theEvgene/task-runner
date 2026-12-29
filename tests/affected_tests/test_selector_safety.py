import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import affected_tests as cli


class SelectorSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "tests").mkdir()
        self.first = "tests/test_first.py"
        (self.root / self.first).write_text(
            "import unittest\nclass Sample(unittest.TestCase):\n    def test_ok(self): pass\n"
        )

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            status = cli.main(["--root", str(self.root), "--json", *args])
        return status, json.loads(out.getvalue())

    def test_implicit_full_selection_requires_explicit_consent(self):
        (self.root / "tests/test_second.py").write_text((self.root / self.first).read_text())
        with patch.object(cli, "_run_suite") as run:
            status, plan = self.invoke("--files", self.first, "tests/test_second.py")
            self.assertEqual(status, 2)
            self.assertIn("--all", plan["error"])
            self.assertEqual(self.invoke("--files", self.first, "--dry-run")[0], 0)
            self.assertEqual(self.invoke("--all", "--dry-run")[0], 0)
            run.assert_not_called()
        self.assertEqual(self.invoke("--all")[0], 0)

    def test_abbreviations_rejected_before_selection(self):
        for flag in ("--a", "--al"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke(flag, "--files")
            self.assertEqual(error.exception.code, 2)

    def test_empty_and_mixed_unmapped_inputs_stop_before_execution(self):
        (self.root / "tests/test_other.py").touch()
        with patch.object(cli, "_run_suite") as run:
            for files in ([], ["missing.py"], [self.first, "missing.py"]):
                status, plan = self.invoke("--files", *files)
                self.assertEqual(status, 2)
                self.assertFalse(plan["ok"])
                self.assertEqual(plan["results"], [])
            run.assert_not_called()
        self.assertEqual(self.invoke("--files", self.first)[0], 0)

    def check_empty(self, path):
        (self.root / path).touch()
        status, plan = self.invoke("--files", path)
        self.assertEqual(status, 1)
        self.assertEqual(plan["results"][0]["exit_code"], 5)

    def test_zero_python_cases(self):
        self.check_empty("tests/test_empty.py")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node_file_wrapper_is_not_a_test(self):
        self.check_empty("tests/empty.test.mjs")

    def test_pytest_collects_functions_and_methods_once_in_mixed_selection(self):
        (self.root / "tests/test_extra.py").write_text("raise AssertionError('unselected')\n")
        (self.root / "tests/unit").mkdir()
        other = "tests/unit/test_other.py"
        (self.root / other).write_text((self.root / self.first).read_text())
        mixed = "tests/unit/test_mixed.py"
        (self.root / mixed).write_text(
            (self.root / self.first).read_text() + "def test_function(tmp_path): assert tmp_path.exists()\n"
        )
        for files, count in [([mixed], 2), ([mixed, other], 3)]:
            status, plan = self.invoke("--files", *files)
            self.assertEqual(status, 0, plan)
            result, = plan["results"]
            self.assertEqual(result["runner"], "pytest")
            self.assertIn(f"{count} passed", result["output_tail"])

    def test_missing_pytest_does_not_fall_back_to_unittest(self):
        (self.root / self.first).write_text("def test_function(): pass\n")
        (self.root / "pytest.py").write_text("raise ImportError('pytest unavailable')\n")
        status, plan = self.invoke("--files", self.first)
        self.assertEqual(status, 1)
        self.assertIn("pytest unavailable", plan["results"][0]["output_tail"])

    def test_pytest_options_cannot_expand_or_suppress_execution(self):
        (self.root / self.first).write_text(
            "from pathlib import Path\ndef test_selected():\n"
            "    with Path('ran').open('a') as f: f.write('x')\n"
        )
        (self.root / "tests/test_neighbor.py").write_text(
            "from pathlib import Path\nPath('neighbor').touch()\ndef test_neighbor(): pass\n"
        )
        for source in ("env", "ini"):
            for option in ("tests", "--collect-only"):
                with self.subTest(source=source, option=option):
                    config = option if source == "ini" else ""
                    (self.root / "pytest.ini").write_text(f"[pytest]\naddopts = {config}\n")
                    with patch.dict(os.environ, PYTEST_ADDOPTS=option if source == "env" else ""):
                        status, plan = self.invoke("--files", self.first)
                    self.assertEqual(status, 0, plan)
                    self.assertFalse((self.root / "neighbor").exists())
                    marker = self.root / "ran"
                    self.assertEqual(marker.read_text(), "x")
                    marker.unlink()

    def test_empty_file_in_mixed_group_fails_cli(self):
        (self.root / "tests/unit").mkdir()
        empty = "tests/unit/test_empty.py"
        other = "tests/unit/test_other.py"
        (self.root / empty).touch()
        for source in ("def test_ok(): pass", (self.root / self.first).read_text()):
            (self.root / other).write_text(source)
            status, plan = self.invoke("--files", empty, other)
            self.assertEqual(status, 1, plan)
            self.assertEqual(plan["results"][0]["exit_code"], 5)
            self.assertIn("test_empty.py", plan["results"][0]["output_tail"])

    def check_literal(self, name, selected, neighbor):
        folder = self.root / "tests/unit"
        folder.mkdir()
        nested = folder / "nested"
        nested.mkdir()
        (nested / "__init__.py").write_text("from pathlib import Path\nPath('foreign').touch()\n")
        for letter in "ab":
            (folder / name.replace("[ab]", letter)).write_text(neighbor)
        (nested / name).write_text(neighbor)
        target = folder / name
        for source, expected in [("", 1), (selected, 0)]:
            target.write_text(source)
            status, plan = self.invoke("--files", target.relative_to(self.root).as_posix())
            self.assertFalse((self.root / "foreign").exists(), plan)
            self.assertEqual(status, expected, plan)
            self.assertEqual((self.root / "selected").exists(), bool(source), plan)
            if not source:
                self.assertEqual(plan["results"][0]["exit_code"], 5)

    def test_literal_unittest_file_without_package_discovery(self):
        source = (
            "from pathlib import Path\nimport unittest\nclass Case(unittest.TestCase):\n"
            "    def test_marker(self): Path('selected').touch()\n"
        )
        self.check_literal("test_[ab].py", source, source.replace("selected", "foreign"))

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_literal_node_file_without_glob_expansion(self):
        source = (
            "import test from 'node:test'; import fs from 'node:fs';\n"
            "test('literal', () => fs.writeFileSync('selected', 'yes'));\n"
        )
        self.check_literal("[ab].test.mjs", source, source.replace("selected", "foreign"))
