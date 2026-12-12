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
        dual = "tests/lenovo_worker/test_queue_table.py"
        cases = {
            "scripts/lenovo_worker/queue_screen.py": {runtime, dual},
            "scripts/lenovo_worker/queue_status.py": {runtime, dual},
            "scripts/lenovo_worker/queue_evidence.py": {runtime, dual},
            "scripts/lenovo_worker/queue_table.py": {runtime, dual},
            "scripts/lenovo_worker/operator_config.py": {runtime, dual},
            "scripts/lan_bridge/wait.py": {runtime, dual},
            "scripts/lenovo_worker/Queue-Status.bat": {entry},
            "scripts/lenovo_worker/Show-Queue.bat": {entry},
            "docs/lenovo-queue-screen.md": {entry},
            "AGENTS.md": {entry},
            runtime: {runtime},
            dual: {dual},
            entry: {entry},
        }
        # Use the actual launcher fixture and a minimal consuming test. The
        # launcher files are graph leaves: no launcher execution is needed.
        launcher = "tests/lenovo_worker/test_unrelated_launcher.py"
        launch_fixture = "tests/lenovo_worker/launch_fixtures.py"
        launch_inputs = ("scripts/lenovo_worker/worker.py",
                         "scripts/lenovo_worker/cleaner.py",
                         "scripts/lenovo_worker/launch.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (*cases, launch_fixture):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, target)
            (root / launcher).write_text(
                "from launch_fixtures import WORKER, CLEANER, LAUNCH\n", encoding="utf-8")
            for path in launch_inputs:
                (root / path).write_text("# launcher graph leaf\n", encoding="utf-8")
            for area in ("lenovo_worker", "mirror_mr", "t_gitlab"):
                unrelated = root / "tests" / area / "test_unrelated.py"
                unrelated.parent.mkdir(parents=True, exist_ok=True)
                unrelated.write_text("import unittest\n", encoding="utf-8")
            for changed, expected in [*(([path], want) for path, want in cases.items()),
                                      (list(cases), {runtime, dual, entry}),
                                      *(([path], {launcher}) for path in
                                        (launch_fixture, *launch_inputs))]:
                with self.subTest(changed=changed):
                    plan = select_affected(root, changed)
                    selected = {path for suite in plan["selected_suites"]
                                for path in suite["test_files"]}
                    self.assertEqual(selected, expected)
                    self.assertEqual(plan["selected_heavy_checks"], [])


if __name__ == "__main__":
    unittest.main()
