"""Tests for dependency-aware affected-test selector (AC8 & P1-BLK-01)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from affected_tests import _all_suites, build_dependency_graph, select_affected  # noqa: E402
import affected_tests  # noqa: E402
import affected_tests_selection as selection  # noqa: E402


class AffectedTestsSelectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = selection._build_graph
        snapshot = None

        def repo_graph(root, *, virtual_files=None):
            nonlocal snapshot
            if root == REPO_ROOT:
                if snapshot is None:
                    snapshot = build(root)
                # Virtual paths already indexed on disk leave the graph unchanged.
                if snapshot[3].issuperset(virtual_files or ()):
                    return snapshot
            return build(root, virtual_files=virtual_files)

        for module in (affected_tests, selection):
            cls.enterClassContext(patch.object(module, "_build_graph", repo_graph))

    def test_jira_source_and_mirror_transport_consumers(self):
        def files(path):
            plan = select_affected(REPO_ROOT, [path])
            return {f for s in plan["selected_suites"] for f in s["test_files"]}

        jira = files("scripts/t-jira.mjs")
        self.assertIn("tests/jira_protocol_skills/system-ca.test.mjs", jira)
        self.assertEqual({Path(f).name for f in jira if f.startswith("tests/two_host_rollout/")},
                         {"apply-host.test.mjs", "apply-host-skills.test.mjs",
                          "lenovo-revision-marker.test.mjs",
                          "t-jira-bridge-manifest.test.mjs"})
        real = "tests/mirror_mr/test_production_transport_import.py"
        fixture = "tests/mirror_mr/test_mirror_mr_real_cli.py"
        transport = files("scripts/t_gitlab/models.py")
        self.assertIn(real, transport)
        self.assertNotIn(fixture, transport)
        observer_fixtures = {"tests/lan_bridge/test_producer_timeout_contract.py",
                             *("tests/pipeline_observer/" + name for name in
                               ("test_cli_e2e.py", "test_worker.py", "test_readback.py"))}
        self.assertTrue(observer_fixtures.isdisjoint(transport))
        self.assertIn("tests/pipeline_observer/test_probe.py", transport)
        self.assertTrue(observer_fixtures <= files("scripts/pipeline_observer/gate.py"))
        self.assertTrue({real, fixture} <= files("scripts/mirror_mr/lenovo_mr_export.py"))
        runbook = "tests/runbook/test_runbook.py"
        self.assertIn(runbook, files("tests/lan_bridge/test_lan_bridge_recovery.py"))
        self.assertNotIn(runbook, files("scripts/lan_bridge/wait.py"))
        self.assertNotIn("tests/t_gitlab/test_agent_routing_and_fail_closed.py", files("docs/lan-bridge.md"))

    def test_docstring_mentions_are_not_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("scripts/data", "docs/data", "tests/example"):
                (root / directory).mkdir(parents=True)
            (root / "docs/explanation.md").write_text("", encoding="utf-8")
            (root / "docs/runtime.md").write_text("", encoding="utf-8")
            (root / "scripts/data/runtime.json").write_text("{}", encoding="utf-8")
            (root / "docs/data/runtime.json").write_text("{}", encoding="utf-8")
            (root / "docs/data/input.md").write_text("input", encoding="utf-8")
            (root / "scripts/example.py").write_text(
                '"""See docs/explanation.md."""\n'
                '# docs/explanation.md\n'
                'open("docs/runtime.md")\n'
                '''child_command = "open('data/runtime.json').read()"\n'''
                r"""open(json.loads(r'"docs/data\/input.md"')).read()""", encoding="utf-8"
            )
            (root / "tests/example/test_example.py").write_text("import example\n", encoding="utf-8")
            fwd, _, _, _ = build_dependency_graph(root)
            self.assertNotIn("docs/explanation.md", fwd["scripts/example.py"])
            self.assertIn("docs/runtime.md", fwd["scripts/example.py"])
            self.assertIn("scripts/data/runtime.json", fwd["scripts/example.py"])
            for path, expected in (("scripts/data/runtime.json", True), ("docs/data/runtime.json", False),
                                   ("docs/data/input.md", True)):
                with self.subTest(path=path):
                    suites = select_affected(root, [path])["selected_suites"]
                    files = [test for suite in suites for test in suite["test_files"]]
                    self.assertEqual(files, ["tests/example/test_example.py"] if expected else [])
            self.assertIn("tests/example", [s["id"] for s in select_affected(root, ["docs/runtime.md"])["selected_suites"]])

    def test_transitive_dependency_selects_only_affected_fast_unit_suites(self) -> None:
        plan = select_affected(REPO_ROOT, ["scripts/t_gitlab/models.py"])
        ids = [s["id"] for s in plan["selected_suites"]]
        self.assertIn("tests/t_gitlab", ids)
        self.assertNotIn("tests/fresh_base", ids)
        self.assertNotIn("tests/release", ids)
        self.assertEqual(plan["default_tier"], "fast-unit")
        self.assertTrue(all(s["tier"] == "fast-unit" for s in plan["selected_suites"]))
        self.assertEqual(plan["selected_heavy_checks"], [])
        self.assertTrue(all(bool(h.get("uncovered_risk")) for h in plan["skipped_heavy_checks"]))

    def test_shared_bridge_change_propagates_to_multiple_dependent_suites(self) -> None:
        plan = select_affected(REPO_ROOT, ["scripts/lan_bridge/lan_bridge.py"])
        ids = [s["id"] for s in plan["selected_suites"]]
        self.assertIn("tests/lan_bridge", ids)
        self.assertIn("tests/t_gitlab", ids)
        self.assertIn("tests/dell_lan", ids)

    def test_all_repo_suites_discovered_and_real_targets_selected(self) -> None:
        _fwd, _rev, files, disk_files = build_dependency_graph(REPO_ROOT)
        suites = _all_suites(files, disk_files=disk_files)
        suite_ids = set(suites.keys())
        for expected in (
            "tests/affected_tests",
            "tests/dco_feature_flags",
            "tests/file_token_guard",
            "tests/jira_protocol_skills",
            "tests/lenovo_hosted_scripts",
            "tests/two_host_rollout",
            "tests/dell-env.test.mjs",
            "tests/t_gitlab",
        ):
            self.assertIn(expected, suite_ids)

        for target, expected_suite in (
            ("scripts/check-file-tokens.mjs", "tests/file_token_guard"),
            ("scripts/two_host_rollout/lib.mjs", "tests/two_host_rollout"),
            ("skills/create-dco-feature-flags-protocol/scripts/dco-feature-flags.mjs", "tests/dco_feature_flags"),
            ("docs/t-gitlab.md", "tests/t_gitlab"),
            ("scripts/t-gitlab.py", "tests/t_gitlab"),
            ("scripts/t_gitlab/core_rebase.py", "tests/t_gitlab"),
        ):
            ids = [s["id"] for s in select_affected(REPO_ROOT, [target])["selected_suites"]]
            self.assertIn(expected_suite, ids, msg=f"{target} missed {expected_suite}: {ids}")

    def test_selector_self_change_and_package_json_mechanism(self) -> None:
        ids = [s["id"] for s in select_affected(REPO_ROOT, ["scripts/affected_tests.py"])["selected_suites"]]
        self.assertIn("tests/affected_tests", ids)

        pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["scripts"]["test:affected"], "node scripts/affected-tests.mjs")

        node_bin = shutil.which("node")
        if not node_bin:
            cand = Path.home() / "AppData/Local/mise/installs/node/24.22.3/node.exe"
            if cand.is_file():
                node_bin = str(cand)
        if node_bin:
            proc = subprocess.run(
                [node_bin, str(REPO_ROOT / "scripts" / "affected-tests.mjs"), "--files", "scripts/t_gitlab/models.py", "--dry-run", "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            out = json.loads(proc.stdout)
            self.assertIn("tests/t_gitlab", [s["id"] for s in out["selected_suites"]])

    def test_deleted_module_avoids_false_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts" / "mod").mkdir(parents=True)
            (root / "tests" / "mod").mkdir(parents=True)
            (root / "scripts" / "mod" / "__init__.py").write_text("", encoding="utf-8")
            (root / "scripts" / "mod" / "keep.py").write_text("from .gone import val\n", encoding="utf-8")
            (root / "tests" / "mod" / "test_mod.py").write_text(
                "import unittest\nfrom mod.keep import val\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
                encoding="utf-8",
            )
            # Notice scripts/mod/gone.py is ALREADY deleted from disk!
            plan = select_affected(root, ["scripts/mod/gone.py"])
            ids = [s["id"] for s in plan["selected_suites"]]
            self.assertIn("tests/mod", ids)

    def test_cli_maps_diff_parser_to_gitlab_tests(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "affected_tests.py"),
                "--files",
                "scripts/t_gitlab/diff_parser.py",
                "--dry-run",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        suites = {suite["id"]: suite for suite in out["selected_suites"]}
        # scripts/t_gitlab/diff_parser.py also reaches tests/t_git through
        # scripts/t_git/pair_adapter.py, and tests/epic_batch through
        # tests/epic_batch/test_mr_contract.py importing core_read.read_diff.
        # The isolated launcher probe imports core_read at startup.
        self.assertEqual(
            sorted(suites),
            ["tests/affected_tests", "tests/epic_batch", "tests/t_git", "tests/t_gitlab"],
        )
        self.assertEqual(
            suites["tests/affected_tests"]["test_files"],
            ["tests/affected_tests/test_selector_minimal.py"],
        )
        self.assertIn(
            "tests/epic_batch/test_mr_contract.py", suites["tests/epic_batch"]["test_files"]
        )
        self.assertIn(
            "tests/t_gitlab/test_followup_inline_diff.py", suites["tests/t_gitlab"]["test_files"]
        )
        self.assertNotIn("results", out)

    def test_cli_runs_selected_test_and_propagates_its_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            suite_dir = root / "tests" / "sample"
            suite_dir.mkdir(parents=True)
            for name, assertion in (("success", "self.assertTrue(True)"), ("failure", "self.fail('fixture failure')")):
                (suite_dir / f"test_{name}.py").write_text(
                    f"import unittest\nclass Sample(unittest.TestCase):\n"
                    f"    def test_{name}(self):\n        {assertion}\n", encoding="utf-8",
                )
            for name, expected_exit in (("success", 0), ("failure", 1)):
                with self.subTest(name=name):
                    target = f"tests/sample/test_{name}.py"
                    proc = subprocess.run(
                        [sys.executable, str(REPO_ROOT / "scripts" / "affected_tests.py"),
                         "--root", str(root), "--files", target, "--json"],
                        cwd=tmp, capture_output=True, text=True, encoding="utf-8", timeout=30,
                    )
                    self.assertEqual(proc.returncode, expected_exit, proc.stderr + proc.stdout)
                    out = json.loads(proc.stdout)
                    result, = out["results"]
                    self.assertEqual(out["ok"], expected_exit == 0)
                    self.assertEqual(result["passed"], out["ok"])
                    self.assertEqual(result["exit_code"], expected_exit)
                    self.assertEqual(result["id"], "tests/sample")
                    self.assertEqual(result["test_files"], [target])
                    self.assertIn(f"test_{name} (", result["output_tail"])

    def test_package_json_excludes_temp_fixture_dell_lan_and_agents_md_granularity(self) -> None:
        pkg_plan = select_affected(REPO_ROOT, ["package.json"])
        pkg_ids = [s["id"] for s in pkg_plan["selected_suites"]]
        self.assertIn("tests/affected_tests", pkg_ids)
        self.assertNotIn("tests/dell_lan", pkg_ids)

        agents_plan = select_affected(REPO_ROOT, ["AGENTS.md"])
        by_id = {s["id"]: s for s in agents_plan["selected_suites"]}
        for expected in ("tests/mirror_mr", "tests/release", "tests/runbook", "tests/start_here"):
            self.assertIn(expected, by_id)
        self.assertEqual(
            by_id["tests/mirror_mr"]["test_files"],
            ["tests/mirror_mr/test_mirror_mr_skill.py"],
        )

        # File-level execution selects only test_mirror_mr_skill.py without running test_mirror_mr_cli.py
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "affected_tests.py"), "--files", "AGENTS.md", "--dry-run", "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        cli_plan = json.loads(proc.stdout)
        mirror = next(s for s in cli_plan["selected_suites"] if s["id"] == "tests/mirror_mr")
        self.assertEqual(mirror["test_files"], ["tests/mirror_mr/test_mirror_mr_skill.py"])

    def test_routing_guard_narrow_selection_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in ("scripts/t_lan", "scripts/t_gitlab", "tests/routing_guard", "tests/t_lan"):
                (root / d).mkdir(parents=True)
            (root / "scripts/routing_guard.py").write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")
            (root / "scripts/t_lan/cli.py").write_text(
                "def main(cmd):\n"
                "    if cmd == 'routing':\n"
                "        import routing_guard\n"
                "        return routing_guard.main([])\n"
                "    return 0\n",
                encoding="utf-8",
            )
            (root / "scripts/t_gitlab/cli.py").write_text(
                "def main(cmd):\n"
                "    if cmd == 'routing':\n"
                "        import routing_guard\n"
                "        return routing_guard.main([])\n"
                "    return 0\n",
                encoding="utf-8",
            )
            (root / "scripts/t-jira.mjs").write_text(
                "export function run(cmd) {\n"
                "  if (cmd === 'routing') return 'scripts/routing_guard.py';\n"
                "  return 'ok';\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "tests/routing_guard/test_routing_guard.py").write_text(
                "import routing_guard\n", encoding="utf-8"
            )
            (root / "tests/t_lan/test_routing_guard_wiring.py").write_text(
                "from t_lan import cli\n"
                "cli.main('routing')\n",
                encoding="utf-8",
            )
            (root / "tests/t_lan/test_unrelated.py").write_text(
                "from t_lan import cli\n"
                "cli.main('status')\n",
                encoding="utf-8",
            )

            guard_files = {
                f
                for s in select_affected(root, ["scripts/routing_guard.py"])["selected_suites"]
                for f in s["test_files"]
            }
            self.assertEqual(
                guard_files,
                {"tests/routing_guard/test_routing_guard.py", "tests/t_lan/test_routing_guard_wiring.py"},
            )

            dispatcher_files = {
                f
                for s in select_affected(root, ["scripts/t_lan/cli.py"])["selected_suites"]
                for f in s["test_files"]
            }
            self.assertEqual(
                dispatcher_files,
                {"tests/t_lan/test_routing_guard_wiring.py", "tests/t_lan/test_unrelated.py"},
            )


if __name__ == "__main__":
    unittest.main()
