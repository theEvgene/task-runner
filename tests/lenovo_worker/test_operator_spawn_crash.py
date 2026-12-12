"""Native offline fault-injection for creation-time containment and handoff."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
from operator_windows import Windows
from operator_config import Refused
import operator_spawn as spawn

WORKER = ROOT / "scripts/lenovo_worker/worker.py"


@contextmanager
def fixture_directory(prefix):
    temp = tempfile.TemporaryDirectory(prefix=prefix)
    try:
        yield temp.name
    finally:
        deadline = time.monotonic() + 5
        while True:
            try:
                temp.cleanup()
                break
            except OSError as error:
                if getattr(error, "winerror", None) != 32 or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


@unittest.skipUnless(os.name == "nt", "native Windows Job Objects required")
class NativeSpawnCrashTests(unittest.TestCase):
    def test_crash_before_pid_and_during_handle_handoff(self):
        import _winapi

        for phase in ("before-pid", "after-handoff"):
            with self.subTest(phase=phase), fixture_directory(prefix="operator-crash-220-") as tmp:
                root = Path(tmp).resolve()
                script = root / "role.py"
                script.write_text("from pathlib import Path\nimport time\n"
                                  "Path(__file__).with_suffix('.ran').touch()\n"
                                  "time.sleep(120)\n", encoding="utf-8")
                spec = {"marker": "role.py",
                        "command": [str(Path(sys.executable).resolve()), str(script)],
                        "binding": {"cwd": str(root)}}
                head = "a" * 40
                launcher = (
                    "import json, os, sys, time\n"
                    "from pathlib import Path\n"
                    "sys.path.insert(0, sys.argv[1])\n"
                    "from operator_windows import Windows\n"
                    "import operator_spawn as spawn\n"
                    "root = Path(sys.argv[2])\n"
                    "def crash(pid):\n"
                    "    tmp = root / 'evidence.tmp'\n"
                    "    tmp.write_text(str(pid))\n"
                    "    os.replace(tmp, root / 'evidence')\n"
                    "    until = time.monotonic() + 20\n"
                    "    while not (root / 'exit').exists() and time.monotonic() < until:\n"
                    "        time.sleep(.02)\n"
                    "    os._exit(73)\n"
                    "if sys.argv[5] == 'before-pid':\n"
                    "    original = spawn.spawn\n"
                    "    def hooked(*args, **kwargs):\n"
                    "        child = original(*args, **kwargs)\n"
                    "        crash(child.dwProcessId)\n"
                    "    spawn.spawn = hooked\n"
                    "else:\n"
                    "    original = Windows.duplicate\n"
                    "    def hooked(self, *args):\n"
                    "        original(self, *args)\n"
                    "        crash(json.loads((root / 'worker.pid').read_text())['pid'])\n"
                    "    Windows.duplicate = hooked\n"
                    "Windows().start(root, 'worker', json.loads(sys.argv[3]), root, sys.argv[4])\n"
                )
                api = Windows()
                process = subprocess.Popen([sys.executable, "-c", launcher, str(WORKER.parent),
                                            str(root), json.dumps(spec), head, phase])
                handle = None
                try:
                    deadline = time.monotonic() + 15
                    while not (root / "evidence").exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue((root / "evidence").is_file(), "native crash boundary not reached")
                    pid = int((root / "evidence").read_text())
                    # Pin the exact fixture child before allowing launcher death.
                    handle = _winapi.OpenProcess(0x00100001, False, pid)
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 0), 258)
                    marker = root / "worker.starting"
                    record = root / "worker.pid"
                    name = json.loads(marker.read_text())["jobName"]
                    job = spawn.open_job(api.k, name)
                    self.assertTrue(job)
                    try:
                        api.safe_job(job)
                        self.assertEqual(api.members(job), {pid})
                    finally:
                        api.k.CloseHandle(job)
                    self.assertEqual(record.exists(), phase == "after-handoff")
                    if record.exists():
                        self.assertNotIn("jobHandle", json.loads(record.read_text())["operator"])
                    (root / "exit").touch()
                    self.assertEqual(process.wait(timeout=10), 73)
                    if phase == "before-pid":
                        # Only the dead launcher held the job handle.
                        self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), 0)
                        self.assertEqual(api.stop(root, "worker", spec)["state"], "not-recorded")
                    else:
                        # The pending durable PID identity supports a verified Stop.
                        self.assertEqual(_winapi.WaitForSingleObject(handle, 0), 258)
                        self.assertEqual(api.stop(root, "worker", spec)["state"], "stopped")
                        self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), 0)
                    self.assertFalse(marker.exists())
                    self.assertFalse(record.exists())
                    self.assertFalse(script.with_suffix(".ran").exists())
                    self.assertEqual(api.start(root, "worker", spec, root, head)["state"], "started")
                    self.assertEqual(api.stop(root, "worker", spec)["state"], "stopped")
                finally:
                    (root / "exit").touch()
                    if process.poll() is None:
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                    try:
                        if handle is not None:
                            if _winapi.WaitForSingleObject(handle, 0) == 258:
                                _winapi.TerminateProcess(handle, 1)
                            _winapi.WaitForSingleObject(handle, 5000)
                    finally:
                        if handle is not None:
                            _winapi.CloseHandle(handle)
                    # Failure cleanup never guesses a PID or kills a foreign process.
                    try:
                        api.stop(root, "worker", spec)
                    except Refused:
                        pass


if __name__ == "__main__":
    unittest.main()
