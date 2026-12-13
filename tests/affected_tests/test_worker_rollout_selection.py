"""Scope #222: real dependencies, not fake launcher paths or mocked argv."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected


class WorkerRolloutSelectionTests(unittest.TestCase):
    def test_exact_scoped_consumers(self):
        desktop = "tests/lenovo_worker/test_desktop_worker.py"
        handoff = "tests/lenovo_worker/test_rollout_handoff.py"
        native = "tests/lenovo_worker/test_restart_task_windows.py"
        entry = "tests/lenovo_worker/test_worker_desktop_entry.py"
        node = "tests/two_host_rollout/worker-handoff.test.mjs"
        prefix = "scripts/lenovo_worker/"
        cases = {
            prefix + "desktop_worker.py": {desktop, handoff},
            prefix + "desktop-links.ps1": {desktop, handoff},
            prefix + "operator_config.py": {desktop, native, handoff},
            prefix + "rollout_evidence.py": {handoff},
            prefix + "rollout_handoff.py": {handoff},
            prefix + "restart_task.py": {native, handoff},
            prefix + "rollout-task.ps1": {native, handoff},
            prefix + "Start-Worker.bat": {entry},
            prefix + "Launch-Worker.bat": set(),
            "tests/lenovo_worker/worker_rollout_fixtures.py": {desktop, handoff},
            desktop: {desktop}, handoff: {handoff}, native: {native}, entry: {entry},
            "scripts/two_host_rollout/worker-handoff.mjs": {node},
            "scripts/two_host_rollout/worker-handoff-contract.mjs": {node},
            "docs/lenovo-worker-desktop.md": {entry}, "AGENTS.md": {entry},
            node: {node},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in cases:
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, dest)
            (root / "tests/lenovo_worker/test_unrelated.py").write_text("import unittest\n", encoding="utf-8")
            for path, expected in cases.items():
                with self.subTest(path=path):
                    plan = select_affected(root, [path])
                    self.assertEqual({f for suite in plan["selected_suites"] for f in suite["test_files"]}, expected)
                    self.assertEqual(plan["selected_heavy_checks"], [])


if __name__ == "__main__":
    unittest.main()
