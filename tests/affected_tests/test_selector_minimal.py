"""Minimal selector tests for narrowed fan-out and heavy suite gating."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import _run_suite, select_affected
from affected_tests_dispatch import active_command_dispatch, make_command_filter
from affected_tests_graph import _resolve_js_imports
from affected_tests_heavy import GITLAB_STARTUP_FILES
from affected_tests_selection import _build_graph


def _heavy_names(plan: dict) -> set[str]:
    return {check["id"] for check in plan.get("selected_heavy_checks", [])}


def _selected_files(plan: dict) -> set[str]:
    return {
        path
        for suite in plan["selected_suites"]
        for path in suite["test_files"]
    }


class RepositorySelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # These cases only change existing paths in the same checkout.
        graph = _build_graph(ROOT)
        dispatch = active_command_dispatch(ROOT)
        # Reuse the real command lookup so each test source is parsed once.
        commands = make_command_filter(ROOT, graph[0], dispatch=dispatch)
        for name, result in (
            ("_build_graph", graph),
            ("active_command_dispatch", dispatch),
            ("make_command_filter", commands),
        ):
            patcher = patch(f"affected_tests_selection.{name}", return_value=result)
            patcher.start()
            cls.addClassCleanup(patcher.stop)

    def test_fast_probe_and_evals_cover_startup_inputs(self) -> None:
        probe = "tests/affected_tests/test_selector_minimal.py"
        for path in sorted(GITLAB_STARTUP_FILES):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())
                plan = select_affected(ROOT, [path], include_heavy=True)
                self.assertIn("evals", _heavy_names(plan))
                self.assertIn(probe, _selected_files(plan))

    def test_selector_subprocess_inputs(self) -> None:
        wrapper = select_affected(ROOT, ["scripts/affected-tests.mjs"])
        self.assertEqual(_selected_files(wrapper), {"tests/affected_tests/test_affected_tests.py"})
        for path in ("scripts/affected_tests.py", "scripts/affected_tests_selection.py"):
            with self.subTest(path=path):
                files = _selected_files(select_affected(ROOT, [path]))
                self.assertIn("tests/affected_tests/test_operation_timing_selection.py", files)

    def test_evals_requires_t_gitlab_change(self) -> None:
        jira_plan = select_affected(
            ROOT, ["scripts/jira_protocol/route.mjs"], include_heavy=True
        )
        self.assertNotIn("evals", _heavy_names(jira_plan))

        gitlab_plan = select_affected(
            ROOT, ["scripts/t_gitlab/cli.py"], include_heavy=True
        )
        self.assertIn("evals", _heavy_names(gitlab_plan))

    def test_docs_routing_does_not_select_token_guard_or_evals(self) -> None:
        plan = select_affected(ROOT, ["docs/runbook.md"], include_heavy=True)
        names = _heavy_names(plan)
        self.assertNotIn("evals", names)
        self.assertIn("token-guard", names)
        self.assertIn("lint-staged", names)

    def test_jira_protocol_route_selects_route_tests(self) -> None:
        plan = select_affected(ROOT, ["scripts/jira_protocol/route.mjs"])
        files = _selected_files(plan)
        self.assertIn("tests/jira_protocol/jira-transition-route.test.mjs", files)

    def test_probe_excludes_unrelated_and_lazy_imports(self) -> None:
        probe = "tests/affected_tests/test_selector_minimal.py"
        for path in (
            "scripts/jira_protocol/route.mjs",
            "scripts/t_gitlab/transfer_review_exec.py",
            "scripts/lan_bridge/queue_metrics.py",
        ):
            with self.subTest(path=path):
                self.assertNotIn(probe, _selected_files(select_affected(ROOT, [path])))


class SelectorMinimalTests(unittest.TestCase):
    def test_launcher_imports_match_startup_inventory(self) -> None:
        # A fresh interpreter avoids imports from test discovery. Load the
        # launcher under a non-main name so no command is dispatched.
        inspect = """
import runpy, sys
from pathlib import Path
root = Path.cwd()
runpy.run_path("scripts/t-gitlab.py")
for module in tuple(sys.modules.values()):
    filename = getattr(module, "__file__", None)
    if filename and (path := Path(filename).resolve()).is_relative_to(root / "scripts"):
        print(path.relative_to(root).as_posix())
"""
        paths = subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", inspect], cwd=ROOT, text=True
        ).splitlines()
        self.assertIn("scripts/t_gitlab/cli.py", paths)
        observed = {"scripts/t-gitlab.py", *paths}
        for name in ("__init__.py", "gate.py", "gate_profile.py", "probe.py"):
            self.assertIn(f"scripts/pipeline_observer/{name}", observed)
        self.assertEqual(observed, GITLAB_STARTUP_FILES)

    def test_startup_initializer_additions_and_deletions(self) -> None:
        probe = "tests/affected_tests/test_selector_minimal.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / probe).parent.mkdir(parents=True)
            (root / probe).touch()
            for package in ("dell_lan", "pipeline_observer", "t_gitlab", "t_lan", "lan_bridge"):
                path = f"scripts/{package}/__init__.py"
                initializer = root / path
                initializer.parent.mkdir(parents=True)
                for change in ("add", "delete"):
                    with self.subTest(package=package, change=change):
                        if change == "add":
                            initializer.touch()
                        else:
                            initializer.unlink()
                        plan = select_affected(root, [path], include_heavy=True)
                        expected = package != "lan_bridge"
                        self.assertEqual(probe in _selected_files(plan), expected)
                        self.assertEqual("evals" in _heavy_names(plan), expected)

    def test_resolve_js_imports_only_includes_file_io_literals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "example.md").write_text("# Example\n", encoding="utf-8")
            (root / "tests").mkdir()
            test_file = root / "tests" / "dummy.test.mjs"
            all_set = {"tests/dummy.test.mjs", "docs/example.md"}

            test_file.write_text(
                "assert.ok(readFileSync('docs/example.md'))\n",
                encoding="utf-8",
            )
            self.assertIn(
                "docs/example.md",
                _resolve_js_imports("tests/dummy.test.mjs", root, all_set),
            )

            test_file.write_text(
                "throw new Error('docs/example.md')\n",
                encoding="utf-8",
            )
            self.assertNotIn(
                "docs/example.md",
                _resolve_js_imports("tests/dummy.test.mjs", root, all_set),
            )

    def test_run_suite_two_file_python_suite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_one.py").write_text(
                "import unittest\n\nclass OneTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (tests_dir / "test_two.py").write_text(
                "import unittest\n\nclass TwoTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            test_files = ["tests/test_one.py", "tests/test_two.py"]
            suite = {
                "id": "mini-py",
                "runner": "python",
                "target": "tests",
                "test_files": test_files,
            }
            result = _run_suite(root, suite, sys.executable, "node")
            self.assertEqual(result["exit_code"], 0)
            self.assertIs(result["passed"], True)
            self.assertEqual(result["test_files"], test_files)

    def test_run_suite_two_empty_modules_returns_exit_code_5(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_a.py").write_text(
                "def helper_a():\n    return 1\n",
                encoding="utf-8",
            )
            (tests_dir / "test_b.py").write_text(
                "def helper_b():\n    return 2\n",
                encoding="utf-8",
            )
            suite = {
                "id": "mini-py-empty",
                "runner": "python",
                "target": "tests",
                "test_files": ["tests/test_a.py", "tests/test_b.py"],
            }
            result = _run_suite(root, suite, sys.executable, "node")
            self.assertEqual(result["exit_code"], 5)
            self.assertIs(result["passed"], False)

    def test_run_suite_one_empty_module_and_one_passing_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_empty.py").write_text(
                "def helper():\n    return 1\n",
                encoding="utf-8",
            )
            (tests_dir / "test_pass.py").write_text(
                "import unittest\n\nclass PassTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            suite = {
                "id": "mini-py-mixed-empty",
                "runner": "python",
                "target": "tests",
                "test_files": ["tests/test_empty.py", "tests/test_pass.py"],
            }
            result = _run_suite(root, suite, sys.executable, "node")
            self.assertEqual(result["exit_code"], 0)
            self.assertIs(result["passed"], True)
            self.assertIn("Ran 1 test", result["output_tail"])

    def test_run_suite_ignores_unselected_failing_neighbor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_one.py").write_text(
                "import unittest\n\nclass OneTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (tests_dir / "test_two.py").write_text(
                "import unittest\n\nclass TwoTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            (tests_dir / "test_neighbor.py").write_text(
                "import unittest\n\nclass NeighborTests(unittest.TestCase):\n    def test_fail(self):\n        self.fail('should not run')\n",
                encoding="utf-8",
            )
            suite = {
                "id": "mini-py-selected",
                "runner": "python",
                "target": "tests",
                "test_files": ["tests/test_one.py", "tests/test_two.py"],
            }
            result = _run_suite(root, suite, sys.executable, "node")
            self.assertEqual(result["exit_code"], 0)
            self.assertIs(result["passed"], True)
            self.assertIn("Ran 2 tests", result["output_tail"])

    def test_run_suite_one_failing_and_one_passing_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_fail.py").write_text(
                "import unittest\n\nclass FailTests(unittest.TestCase):\n    def test_bad(self):\n        self.assertTrue(False)\n",
                encoding="utf-8",
            )
            (tests_dir / "test_pass.py").write_text(
                "import unittest\n\nclass PassTests(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            suite = {
                "id": "mini-py-fail",
                "runner": "python",
                "target": "tests",
                "test_files": ["tests/test_fail.py", "tests/test_pass.py"],
            }
            result = _run_suite(root, suite, sys.executable, "node")
            self.assertEqual(result["exit_code"], 1)
            self.assertIs(result["passed"], False)


if __name__ == "__main__":
    unittest.main()
