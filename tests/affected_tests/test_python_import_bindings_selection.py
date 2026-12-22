"""Symbol-specific Python binding hubs must not propagate unrelated imports."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected  # noqa: E402


class PythonBindingSelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for path, text in {
            "scripts/core/__init__.py": "",
            "scripts/core/hub.py": (
                "import launch as worker_launch\n"
                "import bridge as shared\n"
                "def own():\n    return None\n"
            ),
            "scripts/core/launch.py": "VALUE = 1\n",
            "scripts/core/bridge.py": "VALUE = 1\n",
            "scripts/core/consumer_launch.py": "from core.hub import worker_launch\n",
            "scripts/core/consumer_bridge.py": "from core.hub import shared\n",
            "tests/core/test_launch_consumer.py": (
                "from core.consumer_launch import worker_launch\n"
            ),
            "tests/core/test_bridge_consumer.py": (
                "from core.consumer_bridge import shared\n"
            ),
            "tests/core/test_direct.py": "import launch\n",
            "tests/core/test_hub_module.py": "import core.hub\n",
            "tests/core/test_unrelated.py": "VALUE = 1\n",
        }.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def selected(self, path: str) -> set[str]:
        plan = select_affected(self.root, [path])
        self.assertEqual(plan["selected_heavy_checks"], [])
        return {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }

    def test_bound_symbol_propagates_without_unrelated_hub_imports(self):
        self.assertEqual(self.selected("scripts/core/launch.py"), {
            "tests/core/test_direct.py",
            "tests/core/test_launch_consumer.py",
            "tests/core/test_hub_module.py",
        })
        self.assertEqual(self.selected("scripts/core/bridge.py"), {
            "tests/core/test_bridge_consumer.py",
            "tests/core/test_hub_module.py",
        })
        self.assertEqual(self.selected("scripts/core/consumer_launch.py"), {
            "tests/core/test_launch_consumer.py",
        })

    def test_hub_change_still_selects_every_bound_consumer(self):
        self.assertEqual(self.selected("scripts/core/hub.py"), {
            "tests/core/test_launch_consumer.py",
            "tests/core/test_bridge_consumer.py",
            "tests/core/test_hub_module.py",
        })

    def test_unresolved_symbol_falls_back_to_hub_dependencies(self):
        # A name defined in the hub is not a module binding; importing it keeps
        # the ordinary transitive hub dependency rather than suppressing it.
        extra = self.root / "tests/core/test_own.py"
        extra.write_text("from core.hub import own\n", encoding="utf-8")
        self.assertIn("tests/core/test_own.py", self.selected("scripts/core/hub.py"))
        self.assertIn("tests/core/test_own.py", self.selected("scripts/core/launch.py"))


if __name__ == "__main__":
    unittest.main()
