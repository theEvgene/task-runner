"""Native offline Windows Job Object checks with disposable fixture processes.

No corporate resources or Lenovo host. Tests do not weaken the containment
gate when nested Windows jobs are unavailable: the native check fails.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
from operator_windows import Windows
from operator_config import Refused
import job_tree
import operator_spawn as spawn
import worker_operator as op

WORKER = ROOT / "scripts/lenovo_worker/worker.py"
CLEANER = ROOT / "scripts/lenovo_worker/cleaner.py"
BRIDGE = ROOT / "scripts/lan_bridge/lan_bridge.py"


@contextmanager
def fixture_directory(prefix):
    """Wait for Windows to release terminated fixture processes' log handles."""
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
class NativeOperatorTests(unittest.TestCase):
    def test_force_stop_pinned_nested_tree_and_refuse_changed_identity(self):
        with fixture_directory(prefix="operator-win-220-") as tmp:
            root = Path(tmp).resolve()
            script, child_script = root / "role.py", root / "child.py"
            evidence = root / "children.json"
            # Child starts a detached grandchild but remains in the outer job.
            child_script.write_text(
                "import json, os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
                "creationflags=8, close_fds=True)\n"
                "Path(sys.argv[1]).write_text(json.dumps([os.getpid(), p.pid]))\n"
                "time.sleep(120)\n", encoding="utf-8")
            script.write_text(
                "import subprocess, sys, time\n"
                "sys.path.insert(0, sys.argv[3])\n"
                "import job_tree\n"
                "p = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]], "
                "creationflags=job_tree.CREATE_SUSPENDED)\n"
                "h = job_tree.contain(p.pid)\n"
                "if not h or not job_tree.resume_process(p.pid):\n"
                "    p.kill(); p.wait(); raise SystemExit(2)\n"
                "time.sleep(120)\n", encoding="utf-8")
            exe = str(Path(sys.executable).resolve())
            spec = {"marker": "role.py", "command": [exe, str(script), str(child_script),
                     str(evidence), str(ROOT / "scripts" / "lenovo_worker")], "binding": {"cwd": str(root)}}
            api = Windows()
            head = "a" * 40
            first = api.start(root, "worker", spec, root, head)
            try:
                self.assertEqual(first["state"], "started")
                self.assertEqual(api.start(root, "worker", spec, root, head)["state"], "already-running")
                deadline = time.monotonic() + 15
                while not evidence.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(evidence.is_file(), "nested process evidence missing")
                # The child may be between open/write/close when first seen.
                while time.monotonic() < deadline:
                    try:
                        descendants = json.loads(evidence.read_text(encoding="utf-8"))
                        break
                    except (OSError, ValueError):
                        time.sleep(0.05)
                else:
                    self.fail("nested process evidence unreadable")
                pid_file = root / "worker.pid"
                original = pid_file.read_bytes()
                changed = json.loads(original)
                changed["operator"]["created"] += 1
                pid_file.write_text(json.dumps(changed), encoding="utf-8")
                try:
                    with self.assertRaisesRegex(Refused, "process-identity-mismatch"):
                        api.stop(root, "worker", spec)
                finally:
                    pid_file.write_bytes(original)
                with api.verified(root, "worker", spec) as (state, pid, job, _):
                    self.assertEqual(state, "running")
                    self.assertTrue(set(descendants).issubset(api.members(job)))
                result = api.stop(root, "worker", spec)
                self.assertEqual(result["state"], "stopped")
                self.assertTrue({first["pid"], *descendants}.issubset(result["killedPids"]))
                self.assertFalse(pid_file.exists())
                # A confirmed stop retires its identity before another
                # invocation can inspect a recycled or exiting PID.
                with patch.object(api, "process", side_effect=AssertionError("retired PID consulted")):
                    self.assertEqual(api.stop(root, "worker", spec)["state"], "not-recorded")
                    self.assertEqual(api.inspect(root, "worker", spec, head), ("absent", None))
                restarted = api.start(root, "worker", spec, root, head)
                self.assertEqual(restarted["state"], "started")
                self.assertEqual(api.stop(root, "worker", spec)["state"], "stopped")
            finally:
                # Best effort only against this fixture's proven owned job.
                api.stop(root, "worker", spec)

    def test_crash_after_resume_allows_verified_stop(self):
        with fixture_directory(prefix="operator-resume-220-") as tmp:
            root = Path(tmp).resolve()
            script = root / "role.py"
            script.write_text("import time; time.sleep(120)\n", encoding="utf-8")
            spec = {"marker": "role.py",
                    "command": [str(Path(sys.executable).resolve()), str(script)],
                    "binding": {"cwd": str(root)}}
            head = "a" * 40
            # Abort a disposable launcher at the actual marker-unlink boundary,
            # after resume and the managed PID record, without Python cleanup.
            launcher = (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from operator_windows import Windows\n"
                "root = Path(sys.argv[2])\n"
                "unlink = Path.unlink\n"
                "def crash(path, *args, **kwargs):\n"
                "    if path == root / 'worker.starting': os._exit(73)\n"
                "    return unlink(path, *args, **kwargs)\n"
                "Path.unlink = crash\n"
                "Windows().start(root, 'worker', json.loads(sys.argv[3]), root, sys.argv[4])\n"
            )
            api = Windows()
            try:
                result = subprocess.run([sys.executable, "-c", launcher,
                    str(WORKER.parent), str(root), json.dumps(spec), head], timeout=30)
                self.assertEqual(result.returncode, 73)
                self.assertTrue((root / "worker.starting").is_file())
                self.assertTrue((root / "worker.pid").is_file())
                with self.assertRaisesRegex(Refused, "incomplete-start"):
                    api.inspect(root, "worker", spec, head)
                self.assertEqual(api.stop(root, "worker", spec)["state"], "stopped")
                self.assertFalse((root / "worker.starting").exists())
                self.assertFalse((root / "worker.pid").exists())
                self.assertEqual(api.start(root, "worker", spec, root, head)["state"], "started")
            finally:
                # Only the fixture's verified job is an allowed kill target.
                api.stop(root, "worker", spec)

    def test_two_real_workers_progress_independently_and_force_stop(self):
        import _winapi
        import lan_bridge

        with fixture_directory(prefix="operator-dual-220-") as tmp:
            root = Path(tmp).resolve()
            checkout = root / "checkout"
            worker_dir = checkout / "scripts" / "lenovo_worker"
            bridge_dir = checkout / "scripts" / "lan_bridge"
            for source, target in ((WORKER.parent, worker_dir), (BRIDGE.parent, bridge_dir)):
                target.mkdir(parents=True)
                for path in source.glob("*.py"):
                    shutil.copy2(path, target / path.name)
            self.assertTrue((worker_dir / CLEANER.name).is_file())
            def git(*args):
                subprocess.run(["git", "-C", str(checkout), *args], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            git("init", "-q", "-b", "main")
            # Ignore interpreter bytecode generated by the disposable workers.
            (checkout / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "base")
            share = root / "share"
            share.mkdir()
            config = {"schema": "lenovo-worker-queues/1", "sharedDir": str(share),
                      "trashDir": str(root / "trash"), "workerPoll": 1,
                      "smb": {"fixtureLocalDir": str(share)}, "queues": {}}
            child = root / "job.py"
            child.write_text("import sys,time\nfrom pathlib import Path\n"
                             "Path(sys.argv[1]).write_text('started')\n"
                             "time.sleep(float(sys.argv[2]))\n", encoding="utf-8")
            ids = {}
            for name, delay in (("primary", 60), ("secondary", 0)):
                queue = share / name
                (queue / "jobs").mkdir(parents=True)
                (queue / "results").mkdir()
                key = os.urandom(32)
                key_file = root / (name + ".key")
                key_file.write_bytes(key)
                config["queues"][name] = {"queueDir": str(queue), "keyFile": str(key_file),
                                           "stateDir": str(root / (name + "-state"))}
                job = os.urandom(16).hex()
                ids[name] = job
                payload = lan_bridge.build_job_payload(
                    job, subprocess.list2cmdline([sys.executable, str(child),
                         str(root / (name + ".started")), str(delay)]),
                    str(root), timeout_seconds=120)
                lan_bridge.publish(str(queue / "jobs"), job, lan_bridge.seal(payload, key))
            path = root / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            api = Windows()
            # Retain exact test-owned process handles for failure cleanup.
            # All native creation-time containment and resume calls stay real.
            children = []
            original_spawn = spawn.spawn
            def tracked(*args, **kwargs):
                child = original_spawn(*args, **kwargs)
                current = _winapi.GetCurrentProcess()
                children.append(_winapi.DuplicateHandle(current, child.hProcess, current,
                                                        0, False, 2))
                return child
            try:
                with patch.object(spawn, "spawn", side_effect=tracked):
                    first, code = op.execute("start", path, checkout=checkout, backend=api)
                    self.assertEqual(code, 0, first)
                    self.assertEqual(len(children), 3)
                    second, code = op.execute("start", path, checkout=checkout, backend=api)
                    self.assertEqual(code, 0, second)
                    self.assertEqual(len(children), 3)
                finished = share / "secondary" / "results" / (ids["secondary"] + ".json")
                primary_result = share / "primary" / "results" / (ids["primary"] + ".json")
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if (root / "primary.started").is_file() and finished.is_file():
                        break
                    time.sleep(0.05)
                self.assertTrue((root / "primary.started").is_file())
                self.assertTrue(finished.is_file(), "secondary blocked behind primary")
                self.assertFalse(primary_result.exists())
                payload = lan_bridge.open_envelope(finished.read_bytes(),
                    (root / "secondary.key").read_bytes(), "result", ids["secondary"])
                self.assertEqual(payload["exit_code"], 0)
                receipt, code = op.execute("stop", path, checkout=checkout, backend=api)
                self.assertEqual(code, 0, receipt)
                self.assertTrue(all(_winapi.WaitForSingleObject(h, 5000) == 0 for h in children))
                self.assertEqual(receipt["queues"][0]["ownedUnknown"], [ids["primary"]])
                self.assertEqual(receipt["queues"][1]["ownedUnknown"], [])
                self.assertFalse(primary_result.exists())
            finally:
                # The exact fixture-created handles are safe fallback cleanup,
                # not part of the production stop path.
                for handle in children:
                    try:
                        if _winapi.WaitForSingleObject(handle, 0) == 258:
                            _winapi.TerminateProcess(handle, 1)
                        self.assertEqual(_winapi.WaitForSingleObject(handle, 10000), 0)
                    finally:
                        _winapi.CloseHandle(handle)

    def test_spawn_refusal_can_retry_without_manual_marker_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="operator-retry-220-") as tmp:
            self._exercise_retry(Path(tmp).resolve(), Windows())

    def test_retry_cleanup_requires_exit_signal_and_surfaces_persistent_lock(self):
        for mode in ("transient", "persistent", "wait-timeout"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="operator-retry-220-") as temp:
                root = Path(temp).resolve()
                api = Windows()
                wait = api.k.WaitForSingleObject
                stop = api.stop
                locks = []

                def stop_with_lock(root, role, spec):
                    result = stop(root, role, spec)
                    if result["state"] == "stopped":
                        # Model an inherited log handle still open after Stop.
                        locks.append((root / "worker.log").open("ab"))
                    return result

                def observe_exit(handle, timeout):
                    status = wait(handle, timeout)
                    if locks and timeout and status == 0:
                        if mode == "wait-timeout":
                            return 258
                        if mode == "transient":
                            locks[0].close()
                    return status

                try:
                    with patch.object(api, "stop", side_effect=stop_with_lock), \
                            patch.object(api.k, "WaitForSingleObject", side_effect=observe_exit):
                        if mode == "wait-timeout":
                            with self.assertRaisesRegex(AssertionError, "fixture exit unconfirmed"):
                                self._exercise_retry(root, api)
                            self.assertFalse(locks[0].closed)
                            continue
                        self._exercise_retry(root, api)
                    if mode == "persistent":
                        with self.assertRaises(PermissionError) as caught:
                            shutil.rmtree(root)
                        self.assertEqual(caught.exception.winerror, 32)
                        self.assertEqual(Path(caught.exception.filename), Path(locks[0].name))
                    else:
                        shutil.rmtree(root)
                        self.assertTrue(locks[0].closed)
                        self.assertFalse(root.exists())
                finally:
                    for lock in locks:
                        lock.close()

    def _exercise_retry(self, root, api):
        script = root / "role.py"
        script.write_text("import time; time.sleep(120)\n", encoding="utf-8")
        spec = {"marker": "role.py",
                "command": [str(Path(sys.executable).resolve()), str(script)],
                "binding": {"cwd": str(root)}}
        broken = {**spec, "command": [str(root / "missing-python.exe"), str(script)]}
        head = "a" * 40
        with self.assertRaisesRegex(Refused, "role-spawn-failed"):
            api.start(root, "worker", broken, root, head)
        self.assertFalse((root / "worker.starting").exists())
        self.assertFalse((root / "worker.pid").exists())
        self.assertEqual(api.stop(root, "worker", spec)["state"], "not-recorded")
        try:
            started = api.start(root, "worker", spec, root, head)
            self.assertEqual(started["state"], "started")
            record = json.loads((root / "worker.pid").read_text())
            with api.process(started["pid"]) as handle:
                self.assertTrue(handle)
                self.assertEqual(api.created(handle), record["operator"]["created"])
                self.assertEqual(api.stop(root, "worker", spec)["state"], "stopped")
                # An empty job list doesn't synchronize handle rundown.
                self.assertEqual(api.k.WaitForSingleObject(handle, 5000), 0, "fixture exit unconfirmed")
        finally:
            api.stop(root, "worker", spec)

    def test_foreign_process_with_matching_pid_record_is_not_killed(self):
        with tempfile.TemporaryDirectory(prefix="operator-foreign-220-") as tmp:
            root = Path(tmp)
            exe = str(Path(sys.executable).resolve())
            child = subprocess.Popen([exe, "-c", "import time; time.sleep(60)"])
            try:
                api = Windows()
                with api.process(child.pid) as handle:
                    created = api.created(handle)
                spec = {"marker": "worker.py", "command": [exe, str(root / "worker.py")],
                        "binding": {"cwd": str(root)}}
                (root / "worker.pid").write_text(json.dumps({"pid": child.pid,
                    "marker": spec["marker"], "command": spec["command"], "binding": spec["binding"],
                    "operator": {"schema": "lenovo-operator-role/1", "created": created,
                                 "jobHandle": 1, "revision": "a" * 40}}), encoding="utf-8")
                with self.assertRaisesRegex(Refused, "foreign-command"):
                    api.stop(root, "worker", spec)
                self.assertIsNone(child.poll())
            finally:
                child.kill()  # only this fixture's own Popen handle
                child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
