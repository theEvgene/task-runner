import io
import json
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
