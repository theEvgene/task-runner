"""Exercise the staged gate without running the staged test payloads."""
import json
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

    def test_instruction_contract(self):
        guide = " ".join((ROOT / "docs/agents/test-design.md").read_text(encoding="utf-8").split())
        agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
        for text in (guide, agents):
            self.assertIn("mandatory", text)
            self.assertIn("unrelated input", text)
            self.assertIn("RUNTIME_INPUTS", text)
        self.assertIn("--dry-run --json --files <one-input>", guide)
        self.assertIn("Omit the test path", guide)
        self.assertIn("test included", agents)
        self.assertIn("test excluded", agents)

    def test_unsupported_names_and_ordinary_modules(self):
        for name in ("scripts/spec.py", "tests/testing.py", "tests/special.py"):
            self.stage(name, "pass")
        self.gate()
        for name in ("tests/testSample.py", "tests/spec.py"):
            self.stage(name, "pass")
            self.gate(name)
            self.git("rm", "-f", name)

    def test_mixed_area_uses_distinct_runners(self):
        def plan():
            raw = subprocess.check_output([
                sys.executable, "scripts/affected_tests.py", "--dry-run", "--json",
                "--files", "scripts/service.py",
            ], cwd=self.root)
            return {s["id"]: (s["runner"], s["test_files"])
                    for s in json.loads(raw)["selected_suites"]}

        js = "tests/area/a.test.mjs"
        py = "tests/area/test_b.py"
        self.stage(js, "import '../../scripts/service.py'")
        self.assertEqual(plan(), {"tests/area": ("node", [js])})
        self.stage(py, "import service")
        self.assertEqual(plan(), {"tests/area:node": ("node", [js]),
                                  "tests/area:python": ("python", [py])})
        self.gate()
        module = "scripts/affected_tests_selection.py"
        source = (self.root / module).read_text(encoding="utf-8")
        self.stage(module, source + """
original = select_affected
def select_affected(*args, **kwargs):
    plan = original(*args, **kwargs)
    for suite in plan["selected_suites"]:
        suite["runner"] = "node"
    return plan
""")
        self.gate("expected python runner")

    def test_scoped_graph_follows_staged_helpers_and_skips_unrelated_sources(self):
        module = "scripts/affected_tests_selection.py"
        source = (self.root / module).read_text(encoding="utf-8")
        self.stage(module, source + """
resolve = _resolve_py_imports
def _resolve_py_imports(rel, *args, **kwargs):
    if rel == "scripts/unrelated.py":
        raise AssertionError("unrelated source parsed")
    return resolve(rel, *args, **kwargs)
""")
        self.stage("scripts/unrelated.py", "pass")
        self.stage("tests/test_consumer.py", "import helper")
        self.stage("tests/helper.py", "import service").write_text("pass")
        self.gate()
        self.git("add", "tests/helper.py")
        self.gate("test_consumer.py")

    def test_same_stem_and_timing_inputs_survive_scoping(self):
        (self.root / "scripts/area").mkdir()
        self.stage("scripts/area/component.py", "pass")
        self.stage("tests/area/test_component.py", "pass")
        self.stage("scripts/operation_timings.py", "pass")
        self.stage("tests/test_operation_timings.py", "pass")
        self.gate()
        self.git("rm", "-f", "scripts/area/component.py")
        self.gate("test_component.py")
