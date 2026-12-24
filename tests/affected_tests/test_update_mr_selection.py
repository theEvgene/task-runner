"""Selection contracts for t-gitlab update-mr and advisory diagnostics."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402


class UpdateMrAndAdvisoryFixtureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path, content in {
            "scripts/t_gitlab/__init__.py": "",
            "scripts/t_gitlab/core_mr.py": "def update_mr(): return 'ok'\n",
            "scripts/t_gitlab/overview_readiness.py": "def build_advisory(): return []\n",
            "scripts/t_gitlab/core_ci.py": (
                "from .overview_readiness import build_advisory\n"
                "def run_overview(): return build_advisory()\n"
            ),
            "scripts/t_gitlab/cli_exec.py": (
                "from .core_mr import update_mr\n"
                "from .core_ci import run_overview\n"
                "def dispatch(cmd):\n"
                "    if cmd == 'update-mr': return update_mr()\n"
                "    if cmd == 'overview': return run_overview()\n"
                "    return None\n"
            ),
            "scripts/t_gitlab/cli.py": (
                "from .cli_exec import dispatch\n"
                "def main(argv): return dispatch(argv[0]) if argv else None\n"
            ),
            "scripts/t_gitlab/unknown_helper.py": "def helper(): return 1\n",
            "scripts/t_gitlab/cli_unknown.py": (
                "from .unknown_helper import helper\n"
                "def run(): return helper()\n"
            ),
            "tests/t_gitlab/test_update_mr_cmd.py": (
                "from t_gitlab.cli import main\n"
                "def run(): return main(['update-mr'])\n"
            ),
            "tests/t_gitlab/test_overview_cmd.py": (
                "from t_gitlab.cli import main\n"
                "def run(): return main(['overview'])\n"
            ),
            "tests/t_gitlab/test_unrelated_cmd.py": (
                "from t_gitlab.cli import main\n"
                "def run(): return main(['search'])\n"
            ),
            "tests/t_gitlab/test_unknown_fallback.py": (
                "from t_gitlab.cli_unknown import run\n"
                "def test_run(): return run()\n"
            ),
        }.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def _selected(self, path: str) -> set[str]:
        plan = select_affected(self.root, [path])
        return {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }

    def test_core_mr_selects_update_mr_and_drops_unrelated_commands(self):
        self.assertEqual(
            self._selected("scripts/t_gitlab/core_mr.py"),
            {"tests/t_gitlab/test_update_mr_cmd.py"},
        )

    def test_overview_readiness_selects_advisory_consumers_only(self):
        self.assertEqual(
            self._selected("scripts/t_gitlab/overview_readiness.py"),
            {
                "tests/t_gitlab/test_overview_cmd.py",
                "tests/t_gitlab/test_update_mr_cmd.py",
            },
        )

    def test_unknown_module_preserves_conservative_fallback(self):
        self.assertEqual(
            self._selected("scripts/t_gitlab/unknown_helper.py"),
            {"tests/t_gitlab/test_unknown_fallback.py"},
        )


if __name__ == "__main__":
    unittest.main()
