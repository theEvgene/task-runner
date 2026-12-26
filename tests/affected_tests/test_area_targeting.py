"""Exact single-area selection, direct doc readers, and global propagation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import build_dependency_graph, select_affected  # noqa: E402


class AreaTargetingTests(unittest.TestCase):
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
        self.assertEqual(plan["selected_heavy_checks"], [])
        return {f for suite in plan["selected_suites"] for f in suite["test_files"]}

    def test_single_area_modules_select_only_their_focused_test(self):
        cases = {
            "scripts/t_git/compare.py": "tests/t_git/test_compare.py",
            "scripts/mirror_mr/mirror_pr.py": "tests/mirror_mr/test_mirror_pr.py",
            "scripts/t_gitlab/transfer_review.py": "tests/t_gitlab/test_transfer_review.py",
            "scripts/t_gitlab/discussions.py": "tests/t_gitlab/test_discussions.py",
            "scripts/t_gitlab/refresh.py": "tests/t_gitlab/test_refresh.py",
        }
        for module, test in cases.items():
            self.write(module, "VALUE = 1\n" if module.endswith(".py") else "export {};\n")
            # The focused test reaches the module dynamically, not by import.
            self.write(test, "import unittest\n")
        for area in ("t_git", "mirror_mr", "t_gitlab", "dell_lan"):
            self.write(f"tests/{area}/test_unrelated.py", "import unittest\n")
        for module, expected in cases.items():
            with self.subTest(module=module):
                self.assertEqual(self.selected(module), {expected})

    def test_js_comments_and_display_text_do_not_select_docs(self):
        self.write("docs/ignored.md", "prose\n")
        self.write("docs/runtime.md", "runtime\n")
        self.write(
            "scripts/feature/entry.mjs",
            "// See docs/ignored.md and scripts/feature/ghost.mjs\n"
            "/* docs/ignored.md */\n"
            'export const HELP = "Use docs/ignored.md";\n'
            'function options() { return { hint: "docs/ignored.md" }; }\n'
            'export const runtime = new URL("docs/runtime.md", import.meta.url);\n',
        )
        self.write("scripts/feature/ghost.mjs", "export {};\n")
        self.write(
            "tests/feature/entry.test.mjs",
            'import "../../scripts/feature/entry.mjs";\n',
        )
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.write("tests/docs/test_reader.py", 'open("docs/ignored.md").read()\n')
        self.write("tests/docs/test_runtime.py", "import unittest\n")
        self.assertEqual(self.selected("docs/ignored.md"), {"tests/docs/test_reader.py"})
        self.assertEqual(self.selected("docs/runtime.md"), {"tests/feature/entry.test.mjs"})
        self.assertEqual(self.selected("scripts/feature/ghost.mjs"), set())

    def test_static_template_prose_does_not_select_but_commands_and_interpolation_do(self):
        self.write("docs/ignored.md", "prose\n")
        self.write("docs/runtime.md", "runtime\n")
        self.write("scripts/feature/tool.mjs", "export {};\n")
        self.write(
            "scripts/feature/entry.mjs",
            'export const guide = `See docs/ignored.md`;\n'
            'export const command = `node scripts/feature/tool.mjs --check`;\n'
            'const root = "/repo";\n'
            'export const runtime = `${root}/docs/runtime.md`;\n',
        )
        self.write(
            "tests/feature/entry.test.mjs",
            'import "../../scripts/feature/entry.mjs";\n',
        )
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.assertEqual(self.selected("docs/ignored.md"), set())
        self.assertEqual(self.selected("scripts/feature/tool.mjs"),
                         {"tests/feature/entry.test.mjs"})
        self.assertEqual(self.selected("docs/runtime.md"),
                         {"tests/feature/entry.test.mjs"})

    def test_js_help_variable_can_hold_a_runtime_path(self):
        self.write("docs/runtime.md", "runtime\n")
        self.write("scripts/feature/read.mjs", 'const help = "docs/runtime.md";\nreadFileSync(help);\n')
        test = "tests/feature/read.test.mjs"
        self.write(test, 'import "../../scripts/feature/read.mjs";\n')
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.assertEqual(self.selected("docs/runtime.md"), {test})

    def test_js_command_literal_and_url_base_keep_real_consumers(self):
        self.write("scripts/feature/tool.mjs", "export {};\n")
        self.write("skills/feature/SKILL.md", "# skill\n")
        self.write("skills/feature/agents/openai.yaml", "name: feature\n")
        self.write(
            "scripts/feature/runner.mjs",
            'export const command = "node scripts/feature/tool.mjs";\n'
            'const root = new URL("../..", import.meta.url);\n'
            'export const skill = new URL("skills/feature/SKILL.md", root);\n'
            'export const agent = new URL("skills/feature/agents/openai.yaml", root);\n',
        )
        self.write(
            "tests/feature/runner.test.mjs",
            'import "../../scripts/feature/runner.mjs";\n',
        )
        self.write("tests/feature/unrelated.test.mjs", "// unrelated\n")
        self.write("tests/skill/test_skill.py", 'open("skills/feature/SKILL.md").read()\n')
        self.write("tests/skill/test_agent.py", 'open("skills/feature/agents/openai.yaml").read()\n')
        runner = "tests/feature/runner.test.mjs"
        self.assertEqual(self.selected("scripts/feature/tool.mjs"), {runner})
        self.assertEqual(self.selected("skills/feature/SKILL.md"),
                         {runner, "tests/skill/test_skill.py"})
        self.assertEqual(self.selected("skills/feature/agents/openai.yaml"),
                         {runner, "tests/skill/test_agent.py"})

    def test_python_metadata_literals_do_not_propagate_skill_launchers(self):
        self.write("skills/t-git/scripts/resolve.ps1", "# launcher\n")
        self.write("scripts/dell_lan/branch_push.py", "VALUE = 1\n")
        self.write(
            "scripts/t_git/spec.py",
            'INVOCATION_SPEC = {"launcher": "skills/t-git/scripts/resolve.ps1"}\n',
        )
        self.write(
            "scripts/t_gitlab/workflows.py",
            'INVOCATION_SPEC = {"push": "scripts/dell_lan/branch_push.py"}\n'
            'BRANCH_PUSH_COMMAND = "python scripts/dell_lan/branch_push.py"\n',
        )
        self.write("tests/t_git/test_spec.py", "import t_git.spec\n")
        self.write("tests/t_gitlab/test_workflows.py", "import t_gitlab.workflows\n")
        self.write("tests/dell_lan/test_branch_push.py",
                   'open("scripts/dell_lan/branch_push.py").read()\n')
        self.write("tests/skill/test_launcher.py",
                   'open("skills/t-git/scripts/resolve.ps1").read()\n')
        self.write("tests/skill/test_unrelated.py", "import unittest\n")
        self.assertEqual(self.selected("scripts/t_git/spec.py"), {"tests/t_git/test_spec.py"})
        self.assertEqual(self.selected("scripts/t_gitlab/workflows.py"),
                         {"tests/t_gitlab/test_workflows.py"})
        self.assertEqual(self.selected("scripts/dell_lan/branch_push.py"),
                         {"tests/dell_lan/test_branch_push.py"})
        self.assertEqual(self.selected("skills/t-git/scripts/resolve.ps1"),
                         {"tests/skill/test_launcher.py"})
        fwd, _, _, _ = build_dependency_graph(self.root)
        self.assertNotIn("skills/t-git/scripts/resolve.ps1", fwd["scripts/t_git/spec.py"])
        self.assertNotIn("scripts/dell_lan/branch_push.py", fwd["scripts/t_gitlab/workflows.py"])

    def test_skill_launcher_runtime_inputs_are_narrow(self):
        launcher = "skills/t-gitlab/scripts/resolve.ps1"
        command = "skills/t-gitlab/t-gitlab.cmd"
        consumer = "tests/t_gitlab/test_three_axis_discover.py"
        self.write(launcher, "# launcher\n")
        self.write(command, "@echo off\n")
        self.write("skills/t-gitlab/other.ps1", "# unrelated\n")
        self.write(consumer, "import unittest\n")
        self.write("tests/t_gitlab/test_unrelated.py", "import unittest\n")
        self.assertEqual(self.selected(launcher), {consumer})
        self.assertEqual(self.selected(command), {consumer})
        self.assertEqual(self.selected("skills/t-gitlab/other.ps1"), set())

    def test_global_shared_bridge_still_propagates(self):
        self.write("scripts/lan_bridge/lan_bridge.py", "VALUE = 1\n")
        self.write("scripts/t_git/uses_bridge.py", "from lan_bridge.lan_bridge import VALUE\n")
        self.write("scripts/t_gitlab/uses_bridge.py", "from lan_bridge.lan_bridge import VALUE\n")
        self.write("tests/t_git/test_uses_bridge.py", "import t_git.uses_bridge\n")
        self.write("tests/t_gitlab/test_uses_bridge.py", "import t_gitlab.uses_bridge\n")
        self.write("tests/mirror_mr/test_unrelated.py", "import unittest\n")
        self.assertEqual(self.selected("scripts/lan_bridge/lan_bridge.py"),
                         {"tests/t_git/test_uses_bridge.py",
                          "tests/t_gitlab/test_uses_bridge.py"})

    def test_mirror_mr_preserves_real_import_edges_and_skips_unrelated(self):
        self.write("scripts/mirror_mr/mirror_mr_sync.py", "VALUE = 1\n")
        self.write("scripts/mirror_mr/mirror_mr_common.py", "VALUE = 1\n")
        self.write("tests/mirror_mr/mirror_fixture.py",
                   "import mirror_mr.mirror_mr_sync\nimport mirror_mr.mirror_mr_common\n")
        self.write("tests/mirror_mr/test_mirror_mr_open.py", "import mirror_fixture\n")
        self.write("tests/mirror_mr/test_mirror_mr_skill.py", "import mirror_fixture\n")
        self.write("tests/mirror_mr/test_mirror_mr_discussions.py",
                   "import mirror_mr.mirror_mr_sync\n")
        self.write("tests/mirror_mr/test_mirror_mr_delete_unknown.py",
                   "import test_mirror_mr_discussions\n")
        self.write("tests/mirror_mr/test_unrelated.py", "import unittest\n")
        self.write("tests/t_git/test_unrelated.py", "import unittest\n")

        self.assertEqual(
            self.selected("scripts/mirror_mr/mirror_mr_sync.py"),
            {
                "tests/mirror_mr/test_mirror_mr_open.py",
                "tests/mirror_mr/test_mirror_mr_skill.py",
                "tests/mirror_mr/test_mirror_mr_discussions.py",
                "tests/mirror_mr/test_mirror_mr_delete_unknown.py",
            },
        )
        self.assertEqual(
            self.selected("scripts/mirror_mr/mirror_mr_common.py"),
            {
                "tests/mirror_mr/test_mirror_mr_open.py",
                "tests/mirror_mr/test_mirror_mr_skill.py",
            },
        )
        self.assertEqual(
            self.selected("tests/mirror_mr/mirror_fixture.py"),
            {
                "tests/mirror_mr/test_mirror_mr_open.py",
                "tests/mirror_mr/test_mirror_mr_skill.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
