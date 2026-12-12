"""Real Windows Scheduler on Dell, harmless temporary action only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
from restart_task import native_schedule


@unittest.skipUnless(os.name == "nt", "native Windows Task Scheduler required")
class NativeTaskTests(unittest.TestCase):
    def test_one_shot_trigger_runs_outside_job_in_budget(self):
        with tempfile.TemporaryDirectory(prefix="worker-task-222-") as temp:
            root = Path(temp).resolve()
            script = root / "scripts" / "lenovo_worker" / "rollout_handoff.py"
            script.parent.mkdir(parents=True)
            script.write_text('''import ctypes as C, json, time, sys
from ctypes import wintypes as W
from pathlib import Path
k=C.WinDLL('kernel32',use_last_error=True)
k.GetCurrentProcess.restype=W.HANDLE
k.IsProcessInJob.argtypes=[W.HANDLE,W.HANDLE,C.POINTER(W.BOOL)]
k.IsProcessInJob.restype=W.BOOL
inside=W.BOOL()
known=k.IsProcessInJob(k.GetCurrentProcess(),None,C.byref(inside))
Path('ran.json').write_text(json.dumps({'at':time.time(),'outside':bool(known and not inside.value),'args':sys.argv[1:]}))
''', encoding="utf-8")
            token = uuid.uuid4().hex
            name = "task-runner-worker-restart-" + token
            now = int(time.time())
            try:
                receipt = native_schedule({"checkout": str(root), "token": token,
                                           "notBefore": now + 5, "expiresAt": now + 25})
                self.assertEqual(receipt["taskName"], name)
                deadline = now + 25
                observed = None
                while time.time() < deadline:
                    try:
                        observed = json.loads((root / "ran.json").read_text(encoding="utf-8"))
                        break
                    except (OSError, ValueError):
                        time.sleep(0.1)
                self.assertIsNotNone(observed, "scheduled fixture did not run within budget")
                self.assertTrue(observed["outside"], "scheduler action is contained in a Job Object")
                self.assertEqual(observed["args"], ["run", "--token", token])
                self.assertGreaterEqual(observed["at"], now + 5)
                self.assertLessEqual(observed["at"], deadline)
            finally:
                # Unique task name belongs to this disposable fixture only.
                subprocess.run(["schtasks.exe", "/Delete", "/TN", name, "/F"],
                               capture_output=True, timeout=15, check=False)


if __name__ == "__main__":
    unittest.main()
