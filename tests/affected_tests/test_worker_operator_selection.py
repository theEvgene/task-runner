"""Exact selector edges for the new operator's runtime and static contracts."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from affected_tests import select_affected


class OperatorSelectionTests(unittest.TestCase):
    def test_exact_operator_consumers(self):
        core = "tests/lenovo_worker/test_worker_operator.py"
        native = "tests/lenovo_worker/test_operator_windows.py"
        entry = "tests/lenovo_worker/test_worker_operator_entry.py"
        records = "tests/lenovo_worker/test_operator_record_lifecycle.py"
        abi = "tests/lenovo_worker/test_operator_spawn.py"
        crash = "tests/lenovo_worker/test_operator_spawn_crash.py"
        prefix = "scripts/lenovo_worker/"
        cases = {
            prefix + "launch.py": {core, native},
            prefix + "launch_lock.py": {core, native},
            prefix + "operator_config.py": {core, native, records, abi, crash},
            prefix + "operator_windows.py": {core, native, records, crash},
            prefix + "operator_spawn.py": {core, native, records, abi, crash},
            prefix + "worker_operator.py": {core, native},
            prefix + "Start-Worker.bat": {entry},
            prefix + "Stop-Worker.bat": {entry},
            prefix + "config.queues.example.json": {entry},
            "docs/lenovo-worker-operator.md": {entry},
            "AGENTS.md": {entry},
            core: {core}, native: {native}, entry: {entry}, records: {records},
            abi: {abi}, crash: {crash},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in cases:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, target)
            # Other tests in the same suite are not selected by directory.
            (root / "tests/lenovo_worker/test_unrelated.py").write_text(
                "import unittest\n", encoding="utf-8")
            for path, expected in cases.items():
                with self.subTest(path=path):
                    plan = select_affected(root, [path])
                    selected = {f for suite in plan["selected_suites"] for f in suite["test_files"]}
                    self.assertEqual(selected, expected)
                    self.assertEqual(plan["selected_heavy_checks"], [])


if __name__ == "__main__":
    unittest.main()
