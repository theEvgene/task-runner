"""Exact affected-test selection for the staged Lenovo guard wiring."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected  # noqa: E402


class LenovoGuardSelectionTests(unittest.TestCase):
    def test_only_real_consumers_are_selected(self) -> None:
        guard_test = "tests/lenovo_guard/test_guard.py"
        hook_test = "tests/lenovo_guard/test_hook.py"
        guard = "scripts/lenovo_guard.py"
        precommit = ".husky/pre-commit"
        agents_reader = "tests/start_here/test_start_here.py"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (
                precommit,
                guard,
                guard_test,
                hook_test,
                "AGENTS.md",
                "docs/runbook.md",
            ):
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, dest)

            reader = root / agents_reader
            reader.parent.mkdir(parents=True, exist_ok=True)
            reader.write_text(
                "from pathlib import Path\n"
                "ROOT = Path(__file__).resolve().parents[2]\n"
                'AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")\n',
                encoding="utf-8",
            )
            for directory in ("tests/start_here", "tests/lenovo_guard"):
                (root / directory / "test_unrelated.py").write_text(
                    "import unittest\n", encoding="utf-8"
                )

            cases = {
                precommit: {hook_test},
                guard: {guard_test, hook_test},
                guard_test: {guard_test},
                hook_test: {hook_test},
                "AGENTS.md": {agents_reader},
                # The hook test only stages this path as inert fixture text.
                "docs/runbook.md": set(),
            }
            for changed, expected in cases.items():
                with self.subTest(changed=changed):
                    plan = select_affected(root, [changed])
                    selected = {
                        path
                        for suite in plan["selected_suites"]
                        for path in suite["test_files"]
                    }
                    self.assertEqual(selected, expected)
                    self.assertEqual(plan["selected_heavy_checks"], [])


if __name__ == "__main__":
    unittest.main()
