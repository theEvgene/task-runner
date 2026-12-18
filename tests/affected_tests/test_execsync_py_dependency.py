"""Regression tests for py-launched JS commands and runtime doc inputs."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import build_dependency_graph, select_affected  # noqa: E402


class ExecSyncPyDependencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, path: str, text: str = "") -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def selected(self, path: str) -> set[str]:
        plan = select_affected(self.root, [path])
        return {f for suite in plan["selected_suites"] for f in suite["test_files"]}

    def test_js_execsync_py_launcher_selects_tool_caller(self):
        tool = "scripts/tool.py"
        caller = "tests/feature/runner.test.mjs"
        self.write(tool, "VALUE = 1\n")
        self.write(
            "scripts/feature/runner.mjs",
            'import { execSync } from "node:child_process";\n'
            'execSync("py -3 scripts/tool.py --help");\n',
        )
        self.write(caller, 'import "../../scripts/feature/runner.mjs";\n')
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        forward, _, _, _ = build_dependency_graph(self.root)
        self.assertIn(tool, forward["scripts/feature/runner.mjs"])
        self.assertEqual(self.selected(tool), {caller})

    def test_js_execsync_exe_launchers_select_script_dependencies(self):
        py_tool = "scripts/py_tool.py"
        node_tool = "scripts/feature/node_tool.mjs"
        runner = "scripts/feature/runner.mjs"
        caller = "tests/feature/runner.test.mjs"
        self.write(py_tool, "VALUE = 1\n")
        self.write(node_tool, "export {};\n")
        self.write(
            runner,
            'import { execSync } from "node:child_process";\n'
            'execSync("python.exe scripts/py_tool.py --help");\n'
            'execSync("node.exe scripts/feature/node_tool.mjs");\n',
        )
        self.write(caller, 'import "../../scripts/feature/runner.mjs";\n')
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        forward, _, _, _ = build_dependency_graph(self.root)
        for tool in (py_tool, node_tool):
            with self.subTest(tool=tool):
                self.assertIn(tool, forward[runner])
                self.assertEqual(self.selected(tool), {caller})

    def test_python_subprocess_py_launcher_selects_tool_caller(self):
        tool = "scripts/tool.py"
        caller = "tests/feature/test_python_runner.py"
        self.write(tool, "VALUE = 1\n")
        self.write(
            "scripts/feature_runner.py",
            "import subprocess\n"
            'subprocess.run("py -3 scripts/tool.py --help", check=False)\n',
        )
        self.write(caller, "from feature_runner import main\n")
        self.write("tests/feature/test_unrelated.py", "import unittest\n")
        self.assertEqual(self.selected(tool), {caller})

    def test_env_launcher_and_relative_runtime_read_stay_dependencies(self):
        tool = "scripts/feature/tool.mjs"
        doc = "docs/runtime.md"
        runner = "tests/runner.mjs"
        caller = "tests/feature/runner.test.mjs"
        self.write(tool, "export {};\n")
        self.write(doc, "runtime\n")
        self.write("scripts/ignored.py", "VALUE = 1\n")
        self.write(
            runner,
            'import { execSync } from "node:child_process";\n'
            'import { readFileSync } from "node:fs";\n'
            'execSync("env node scripts/feature/tool.mjs --help");\n'
            'readFileSync("../docs/runtime.md", "utf8");\n'
            'export const guide = "Use py -3 scripts/ignored.py --help";\n',
        )
        self.write(caller, 'import "../runner.mjs";\n')
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.assertEqual(self.selected(tool), {caller})
        self.assertEqual(self.selected(doc), {caller})
        self.assertEqual(self.selected("scripts/ignored.py"), set())

    def test_docs_runtime_dependency_survives_and_prose_does_not_match(self):
        runner = "scripts/feature/runner.mjs"
        caller = "tests/feature/runner.test.mjs"
        self.write("scripts/tool.py", "VALUE = 1\n")
        self.write("scripts/ignored.py", "VALUE = 1\n")
        self.write("docs/runtime.md", "runtime\n")
        self.write("docs/ignored.md", "prose\n")
        self.write(
            runner,
            'import { execSync } from "node:child_process";\n'
            'import { readFileSync } from "node:fs";\n'
            'execSync("py -3 scripts/tool.py --help");\n'
            '// execSync("py -3 scripts/commented.py --help");\n'
            'export const guide = "Use py -3 scripts/ignored.py --help";\n'
            'export function usage() {\n'
            '  return { help: "py -3 scripts/ignored.py --help",\n'
            '           message: "docs/ignored.md" };\n'
            '}\n'
            'readFileSync("docs/runtime.md", "utf8");\n',
        )
        self.write(caller, 'import "../../scripts/feature/runner.mjs";\n')
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.assertEqual(self.selected("docs/runtime.md"), {caller})
        self.assertEqual(self.selected("scripts/ignored.py"), set())
        self.assertEqual(self.selected("docs/ignored.md"), set())
        forward, _, _, _ = build_dependency_graph(self.root)
        self.assertNotIn("scripts/ignored.py", forward[runner])
        self.assertNotIn("docs/ignored.md", forward[runner])
        self.assertNotIn("scripts/commented.py", forward[runner])


if __name__ == "__main__":
    unittest.main()
