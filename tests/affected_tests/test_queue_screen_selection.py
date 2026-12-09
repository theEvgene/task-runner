"""Exact selection for runtime and static queue-screen contract inputs."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected


class QueueScreenSelectionTests(unittest.TestCase):
    def test_screen_inputs_select_only_the_actual_consumers(self):
        runtime = "tests/lenovo_worker/test_queue_screen.py"
        entry = "tests/lenovo_worker/test_queue_screen_entry.py"
        cases = {
            "scripts/lenovo_worker/queue_screen.py": {runtime},
            "scripts/lenovo_worker/queue_status.py": {runtime},
            "scripts/lenovo_worker/Show-Queue.bat": {entry},
            "docs/lenovo-queue-screen.md": {entry},
            "AGENTS.md": {entry},
            runtime: {runtime},
            entry: {entry},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (*cases, "tests/lenovo_worker/launch_fixtures.py"):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, target)
            for area in ("lenovo_worker", "mirror_mr", "t_gitlab"):
                unrelated = root / "tests" / area / "test_unrelated.py"
                unrelated.parent.mkdir(parents=True, exist_ok=True)
                unrelated.write_text("import unittest\n", encoding="utf-8")
            for changed, expected in [*(([path], want) for path, want in cases.items()),
                                      (list(cases), {runtime, entry})]:
                with self.subTest(changed=changed):
                    plan = select_affected(root, changed)
                    selected = {path for suite in plan["selected_suites"]
                                for path in suite["test_files"]}
                    self.assertEqual(selected, expected)
                    self.assertEqual(plan["selected_heavy_checks"], [])


if __name__ == "__main__":
    unittest.main()
