"""Exercise the staged gate without running the staged test payloads."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts/check_test_selection.py"


class SelectionGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q")
        (self.root / "scripts").mkdir()
        for source in (ROOT / "scripts").glob("affected_tests*.py"):
            shutil.copy(source, self.root / "scripts")
        self.git("add", "scripts")
        self.stage("scripts/service.py", "raise RuntimeError")
        self.stage("tests/helper.py", "pass")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def stage(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
        self.git("add", name)
        return path

    def gate(self, error=None):
        result = subprocess.run([sys.executable, "-I", GATE], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, int(error is not None), result.stderr)
        if error:
            self.assertIn(error, result.stderr)

    def test_partial_add_modify_rename_and_delete(self):
        self.assertIn("python -I scripts/check_test_selection.py",
                      (ROOT / ".husky/pre-commit").read_text())
        name = "tests/test_sample.py"
        path = self.stage(name, "import helper")
        path.write_text("import service")
        self.gate("no staged non-test input")
        self.git("add", name)
        path.write_text("pass")
        self.gate()
        self.git("-c", "user.name=Test", "-c", "user.email=t@example.org",
                 "commit", "-qm", "base")
        self.git("add", name)
        self.gate(name)
        self.git("mv", name, "tests/sample_test.py")
        self.gate("unsupported")
        self.git("rm", "-f", "tests/sample_test.py")
        self.gate()

    def test_runtime_registration_must_be_staged_and_exist(self):
        name = "tests/sample.test.mjs"
        self.stage(name, "throw Error()")
        module = "scripts/affected_tests_selection.py"
        source = (self.root / module).read_text(encoding="utf-8")
        registration = f"\nRUNTIME_INPUTS[{name!r}] = {{'scripts/service.py'}}\n"
        (self.root / module).write_text(source + registration, encoding="utf-8")
        self.gate(name)
        self.git("add", module)
        self.gate()
        self.git("rm", "-f", "scripts/service.py")
        self.gate(name)

    def test_each_target_and_unsupported_node_name(self):
        self.stage("tests/test_valid.py", "import service")
        self.stage("tests/sample.test.js", "import '../scripts/service.py'")
        self.gate("unsupported")
        self.git("mv", "tests/sample.test.js", "tests/sample.test.mjs")
        self.gate()
        self.stage("tests/test_orphan.py", "pass")
        self.gate("test_orphan.py")
