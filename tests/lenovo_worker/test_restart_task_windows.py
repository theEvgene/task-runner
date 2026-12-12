"""Real Windows Task Scheduler and Job Objects on Dell; disposable fixtures only."""
import ctypes as C
from ctypes import wintypes as W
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
WORKER = ROOT / "scripts" / "lenovo_worker"
sys.path.insert(0, str(WORKER))
import operator_spawn
from restart_task import independent, native_schedule

H, D, B, P = W.HANDLE, W.DWORD, W.BOOL, C.c_void_p
KERNEL = C.WinDLL("kernel32", use_last_error=True)
for _name, _args, _result in (
    ("CreateJobObjectW", [P, W.LPCWSTR], H),
    ("OpenProcess", [D, B, D], H),
    ("AssignProcessToJobObject", [H, H], B),
    ("TerminateJobObject", [H, D], B),
    ("CloseHandle", [H], B),
):
    _fn = getattr(KERNEL, _name)
    _fn.argtypes, _fn.restype = _args, _result


def wait_file(path, deadline, label):
    while time.time() < deadline:
        if path.is_file():
            return
        time.sleep(0.1)
    raise AssertionError(f"{label} did not materialise within budget")


def wait_json(path, deadline, label):
    wait_file(path, deadline, label)
    while time.time() < deadline:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.1)
    raise AssertionError(f"{label} stayed unreadable within budget")


@unittest.skipUnless(os.name == "nt", "native Windows Task Scheduler and Job Objects required")
class NativeTaskTests(unittest.TestCase):
    """The restart must be outside the worker's job, not outside every job."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="worker-restart-222-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.job_name = operator_spawn.new_name()
        self.job = KERNEL.CreateJobObjectW(None, self.job_name)
        self.assertTrue(self.job, f"fixture job creation failed: {C.get_last_error()}")
        self.token = uuid.uuid4().hex
        self.task = "task-runner-worker-restart-" + self.token
        self.children = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.job:
            KERNEL.TerminateJobObject(self.job, 1)
            KERNEL.CloseHandle(self.job)
            self.job = None
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
        # Unique task name belongs to this disposable fixture only.
        subprocess.run(["schtasks.exe", "/Delete", "/TN", self.task, "/F"],
                       capture_output=True, timeout=15, check=False)

    def spawn(self, code, *args):
        child = subprocess.Popen([sys.executable, "-c", code, *args])
        self.children.append(child)
        return child

    def assign(self, child):
        handle = KERNEL.OpenProcess(0x1F0FFF, False, child.pid)
        self.assertTrue(handle, f"process open failed: {C.get_last_error()}")
        try:
            self.assertTrue(KERNEL.AssignProcessToJobObject(self.job, handle),
                            f"job assignment failed: {C.get_last_error()}")
        finally:
            KERNEL.CloseHandle(handle)

    def member_check(self):
        """Run the real independence check inside the fixture worker job."""
        config_path = self.root / "fixture-configs.json"
        config_path.write_text(json.dumps({"q": {"stateDir": str(self.state)}}), encoding="utf-8")
        # Positive control: the record and job are valid and readable from here,
        # so the member refusal below is membership, not an unverifiable job.
        independent(json.loads(config_path.read_text(encoding="utf-8")))
        refusal = self.root / "member.json"
        helper = (
            "import json, sys, time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(WORKER)!r})\n"
            "from operator_config import Refused\n"
            "from restart_task import independent\n"
            "Path(sys.argv[1]).write_text('ready', encoding='utf-8')\n"
            "while not Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
            "try:\n"
            "    independent(json.loads(Path(sys.argv[3]).read_text()))\n"
            "    out = {'refused': None}\n"
            "except Refused as error:\n"
            "    out = {'refused': str(error)}\n"
            "Path(sys.argv[4]).write_text(json.dumps(out), encoding='utf-8')\n"
        )
        member = self.spawn(helper, str(self.root / "member.ready"),
                            str(self.root / "member.go"), str(config_path), str(refusal))
        wait_file(self.root / "member.ready", time.time() + 20, "member ready")
        self.assign(member)
        (self.root / "member.go").write_text("go", encoding="utf-8")
        self.assertEqual(wait_json(refusal, time.time() + 20, "member refusal"),
                         {"refused": "restart-not-independent"})

    def test_worker_job_member_is_refused_and_scheduler_task_survives_stop(self):
        worker = self.spawn("import time; time.sleep(120)")
        self.assign(worker)
        record = {"pid": worker.pid, "marker": "worker.py", "command": [],
                  "binding": {"cwd": str(self.root)},
                  "operator": {"schema": "lenovo-operator-role/2", "jobName": self.job_name,
                               "created": int(time.time()), "revision": "a" * 40}}
        (self.state / "worker.pid").write_text(json.dumps(record), encoding="utf-8")
        # A process inside the worker's own job must fail closed.
        self.member_check()

        # A real Task Scheduler action must accept its scheduler job and live on.
        script = self.root / "scripts" / "lenovo_worker" / "rollout_handoff.py"
        script.parent.mkdir(parents=True)
        script.write_text(
            "import ctypes as C, json, sys, time\n"
            "from ctypes import wintypes as W\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(WORKER)!r})\n"
            "from restart_task import independent\n"
            "k = C.WinDLL('kernel32', use_last_error=True)\n"
            "k.GetCurrentProcess.restype = W.HANDLE\n"
            "k.IsProcessInJob.argtypes = [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)]\n"
            "k.IsProcessInJob.restype = W.BOOL\n"
            "b = W.BOOL()\n"
            "k.IsProcessInJob(k.GetCurrentProcess(), None, C.byref(b))\n"
            f"configs = {{'q': {{'stateDir': {str(self.state)!r}}}}}\n"
            "independent(configs)\n"
            f"Path({str(self.root / 'started.json')!r}).write_text(json.dumps({{'at': time.time(), "
            "'insideAny': bool(b.value), 'args': sys.argv[1:]}), encoding='utf-8')\n"
            "time.sleep(3)\n"
            "independent(configs)\n"
            f"Path({str(self.root / 'ran.json')!r}).write_text(json.dumps({{'at': time.time(), "
            "'independent': True, 'args': sys.argv[1:]}), encoding='utf-8')\n",
            encoding="utf-8")
        now = int(time.time())
        receipt = native_schedule({"checkout": str(self.root), "token": self.token,
                                   "notBefore": now + 5, "expiresAt": now + 25})
        self.assertEqual(receipt["taskName"], self.task)
        deadline = now + 25
        started = wait_json(self.root / "started.json", deadline, "scheduled check")
        self.assertEqual(started["args"], ["run", "--token", self.token])
        # This is the AC4 regression: Windows 11 gives the action its own job.
        self.assertTrue(started["insideAny"], "scheduler action unexpectedly in no Job Object")
        # Terminating the worker's job must not be able to kill the restart.
        terminated = time.time()
        self.assertTrue(KERNEL.TerminateJobObject(self.job, 1), "job termination failed")
        KERNEL.CloseHandle(self.job)
        self.job = None
        ran = wait_json(self.root / "ran.json", deadline, "surviving action")
        self.assertTrue(ran["independent"])
        self.assertEqual(ran["args"], ["run", "--token", self.token])
        self.assertGreaterEqual(ran["at"], terminated)
        # The original worker really died with its job.
        worker.wait(timeout=10)
        self.assertIsNotNone(worker.returncode)


if __name__ == "__main__":
    unittest.main()
