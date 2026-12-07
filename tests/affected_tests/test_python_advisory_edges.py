"""Selection contracts for literal CLI routing guidance versus runtime inputs."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests import build_dependency_graph, select_affected  # noqa: E402

DIFF = "scripts/t_gitlab/diff_parser.py"
GITLAB_ENTRY = "scripts/t-gitlab.py"
GITLAB_WORKFLOWS = "scripts/t_gitlab/workflows.py"
LAN_WORKFLOWS = "scripts/t_lan/workflows.py"
LAN_PACKING = "scripts/t_lan/packing.py"
SHARED = "scripts/lan_bridge/lan_bridge.py"
GITLAB_TEST = "tests/t_gitlab/test_followup_inline_diff.py"
LAN_TEST = "tests/t_lan/test_cli_contract.py"


class PythonAdvisoryEdgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path, content in {
            DIFF: "def parse(): pass\n",
            GITLAB_ENTRY: "from t_gitlab.cli import main\n",
            "scripts/t_gitlab/__init__.py": "",
            "scripts/t_gitlab/core_read.py": "from .diff_parser import parse\n",
            GITLAB_WORKFLOWS: "def render_workflows(): pass\n",
            "scripts/t_gitlab/cli.py": (
                "from .core_read import parse\n"
                "from .workflows import render_workflows\n"
                "from .bridge_runner import bridge\n"
            ),
            "scripts/t_gitlab/bridge_runner.py": "import lan_bridge as bridge\n",
            "scripts/t_lan/__init__.py": "",
            LAN_WORKFLOWS: (
                'BOUNDARY_RULES: dict[str, str] = {\n'
                '    "git_and_gitlab": "Use t-gitlab (scripts/t-gitlab.py) '
                'for GitLab MR/CI and docs/dell-lan.md for branch transport/push.",\n'
                '}\n'
                'def render_workflows(): return BOUNDARY_RULES\n'
            ),
            LAN_PACKING: (
                'from ._foundation import bridge\n'
                'from .models import TLanError\n'
                'def check_domain_boundaries():\n'
                '    raise TLanError("boundary_gitlab_delegation", '
                'hint="Use `scripts/t-gitlab.py` for GitLab MR/CI operations '
                'over the signed bridge")\n'
            ),
            "scripts/t_lan/models.py": "class TLanError(Exception): pass\n",
            "scripts/t_lan/_foundation.py": "import lan_bridge as bridge\n",
            "scripts/t_lan/cli.py": (
                "from .workflows import render_workflows\n"
                "from .packing import check_domain_boundaries\n"
            ),
            SHARED: "",
            GITLAB_TEST: ("from t_gitlab.cli import main\n"
                          'CLI = "scripts/t-gitlab.py"\n'),
            LAN_TEST: "from t_lan.cli import main\n",
            "tests/t_lan/test_unrelated.py": "",
            "docs/dell-lan.md": "# branch transport\n",
        }.items():
            self.write(path, content)

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def selected(self, path):
        plan = select_affected(self.root, [path])
        return {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }

    def test_literal_routing_guidance_is_not_a_runtime_edge(self):
        forward, _, _, _ = build_dependency_graph(self.root)
        for producer in (LAN_WORKFLOWS, LAN_PACKING):
            with self.subTest(producer=producer):
                self.assertNotIn(GITLAB_ENTRY, forward[producer])
        self.assertEqual(self.selected(DIFF), {GITLAB_TEST})
        self.assertEqual(self.selected(GITLAB_ENTRY), {GITLAB_TEST})

    def test_real_read_or_command_in_the_same_source_is_not_suppressed(self):
        for producer, runtime_code in (
            (LAN_WORKFLOWS, '\nopen("scripts/t-gitlab.py").read()\n'),
            (LAN_PACKING, '\nimport subprocess\nsubprocess.run(["python", "scripts/t-gitlab.py"])\n'),
        ):
            with self.subTest(producer=producer):
                original = (self.root / producer).read_text(encoding="utf-8")
                self.write(producer, original + runtime_code)
                forward, _, _, _ = build_dependency_graph(self.root)
                self.assertIn(GITLAB_ENTRY, forward[producer])
                self.assertEqual(self.selected(DIFF), {GITLAB_TEST, LAN_TEST})
                self.write(producer, original)
        self.assertEqual(self.selected(DIFF), {GITLAB_TEST})

    def test_same_basename_and_shared_runtime_consumers(self):
        forward, _, _, _ = build_dependency_graph(self.root)
        self.assertIn(GITLAB_WORKFLOWS, forward["scripts/t_gitlab/cli.py"])
        self.assertNotIn(LAN_WORKFLOWS, forward["scripts/t_gitlab/cli.py"])
        self.assertIn(LAN_WORKFLOWS, forward["scripts/t_lan/cli.py"])
        self.assertNotIn(GITLAB_WORKFLOWS, forward["scripts/t_lan/cli.py"])
        self.assertEqual(self.selected(GITLAB_WORKFLOWS), {GITLAB_TEST})
        self.assertEqual(self.selected(LAN_WORKFLOWS), {LAN_TEST})
        self.assertEqual(self.selected(LAN_PACKING), {LAN_TEST})
        self.assertEqual(self.selected(SHARED), {GITLAB_TEST, LAN_TEST})


if __name__ == "__main__":
    unittest.main()
