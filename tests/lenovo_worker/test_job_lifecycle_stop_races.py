"""Job lifecycle stop races: proven tree termination vs genuine unknown.

Covers taskkill exit 128/255 when the child exits on its own, taskkill
timeout, wait timeout after a proven tree kill, and unproven Job Object
state staying owned/unknown instead of sealing a false terminal result.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
WORKER_DIR = ROOT / "scripts" / "lenovo_worker"
BRIDGE_DIR = ROOT / "scripts" / "lan_bridge"
sys.path.insert(0, str(BRIDGE_DIR))
sys.path.insert(0, str(WORKER_DIR))

import job_lifecycle  # noqa: E402
import lan_bridge  # noqa: E402
import worker  # noqa: E402


def command_for(*parts: object) -> str:
    values = [os.fspath(part) for part in parts]
    if os.name == "nt":
        return subprocess.list2cmdline(values)
    return shlex.join(values)


class StopRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = self.root / "sleepy_child.py"
        self.fixture.write_text(
            "import pathlib, sys, time\n"
            "active = pathlib.Path(sys.argv[1])\n"
            "runs = pathlib.Path(sys.argv[2])\n"
            "runs.parent.mkdir(parents=True, exist_ok=True)\n"
            "with runs.open('a', encoding='utf-8') as handle:\n"
            "    handle.write('run\\n')\n"
            "active.write_text(str(__import__('os').getpid()), "
            "encoding='ascii')\n"
            "time.sleep(float(sys.argv[3]))\n",
            encoding="utf-8")

    def wait_until(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("fixture condition did not become true")

    def start_owned(self, name: str, delay: float):
        active = self.root / f"{name}.active"
        runs = self.root / f"{name}.runs"
        owned = job_lifecycle.OwnedProcess(
            command_for(sys.executable, self.fixture, active, runs,
                        str(delay)),
            os.fspath(self.root))
        owned.start()
        self.addCleanup(self._force_cleanup, owned)
        return owned, active, runs

    def _force_cleanup(self, owned) -> None:
        proc = owned.process
        if proc is None:
            return
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=False)
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        try:
            owned._close_job()
        except Exception:
            pass

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_taskkill_255_race_child_exits_during_stop(self) -> None:
        for code in (128, 255):
            with self.subTest(taskkill_code=code):
                owned, active, runs = self.start_owned(
                    f"race-{code}", 0.2)
                self.wait_until(active.exists)

                def exiting_taskkill(*args, **kwargs):
                    owned.process.wait(timeout=5)
                    return subprocess.CompletedProcess(
                        args[0] if args else [], code)

                with mock.patch.object(
                        job_lifecycle, "_taskkill_tree",
                        side_effect=exiting_taskkill):
                    stdout, stderr, exit_code, signal_name = owned.stop()
                self.assertEqual(exit_code, 0)
                self.assertIsNone(signal_name)
                self.assertIsNotNone(owned.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_taskkill_255_proves_job_termination_and_settles(self) -> None:
        owned, active, _ = self.start_owned("kill-255", 5.0)
        self.wait_until(active.exists)
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.5):
            with mock.patch.object(
                    job_lifecycle, "_taskkill_tree",
                    return_value=subprocess.CompletedProcess([], 255)):
                stdout, stderr, exit_code, signal_name = owned.stop()
        self.assertIsInstance(exit_code, int)
        self.assertIsNone(signal_name)
        self.assertIsNotNone(owned.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_taskkill_timeout_falls_back_to_job_termination(self) -> None:
        owned, active, _ = self.start_owned("kill-timeout", 5.0)
        self.wait_until(active.exists)
        started = time.monotonic()
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.5):
            with mock.patch.object(
                    job_lifecycle, "_taskkill_tree",
                    side_effect=subprocess.TimeoutExpired(
                        ["taskkill"], 0.5)):
                stdout, stderr, exit_code, signal_name = owned.stop()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsInstance(exit_code, int)
        self.assertIsNone(signal_name)
        self.assertIsNotNone(owned.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_unproven_job_state_stays_unknown(self) -> None:
        owned, active, _ = self.start_owned("unproven", 5.0)
        self.wait_until(active.exists)
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.1):
            with mock.patch.object(
                    job_lifecycle, "_taskkill_tree",
                    return_value=subprocess.CompletedProcess([], 255)):
                with mock.patch.object(
                        job_lifecycle.job_tree, "terminate_job",
                        return_value=False):
                    with mock.patch.object(
                            owned, "_job_members",
                            return_value={int(owned.process.pid)}):
                        with self.assertRaises(
                                job_lifecycle.TreeTerminationUnknown):
                            owned.stop()
        self.assertIsNone(owned.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_failed_terminate_with_empty_job_state_is_proven(self) -> None:
        owned, active, _ = self.start_owned("empty-proof", 0.15)
        self.wait_until(active.exists)
        owned.process.wait(timeout=5)
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.2):
            with mock.patch.object(
                    job_lifecycle.job_tree, "terminate_job",
                    return_value=False):
                stdout, stderr, exit_code, _ = owned.stop()
        self.assertEqual(exit_code, 0)

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_wait_timeout_after_tree_proof_settles_partial_output(self) -> None:
        owned, active, _ = self.start_owned("wait-partial", 5.0)
        self.wait_until(active.exists)
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.5):
            with mock.patch.object(
                    owned.process, "communicate",
                    side_effect=subprocess.TimeoutExpired(
                        ["cmd"], 0.5, output="partial-out",
                        stderr="partial-err")):
                stdout, stderr, exit_code, _ = owned.stop()
        self.assertEqual(stdout, "partial-out")
        self.assertEqual(stderr, "partial-err")
        self.assertIsInstance(exit_code, int)
        self.assertIsNotNone(owned.process.poll())

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_wait_timeout_without_root_exit_stays_unknown(self) -> None:
        class StuckProcess:
            pid = 424242
            stdout = None
            stderr = None

            def poll(self):
                return None

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(["cmd"], timeout)

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(["cmd"], timeout)

            def kill(self):
                pass

        owned = job_lifecycle.OwnedProcess("cmd", os.fspath(self.root))
        owned.process = StuckProcess()
        owned._job = 123
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.05):
            with mock.patch.object(
                    owned, "_terminate_and_prove_job", return_value=True):
                with mock.patch.object(
                        job_lifecycle.job_tree, "close_job"):
                    with mock.patch.object(
                            job_lifecycle.job_tree, "reap_descendants"):
                        with self.assertRaises(
                                job_lifecycle.TreeTerminationUnknown):
                            owned.stop()

    @unittest.skipUnless(os.name == "nt", "Windows taskkill contract")
    def test_timeout_race_seals_once_and_second_run_does_not_exit_3(self):
        queue = self.root / "queue"
        (queue / "jobs").mkdir(parents=True)
        (queue / "results").mkdir()
        key = bytes(range(32))
        workdir = self.root / "work"
        workdir.mkdir()
        active = self.root / "worker.active"
        runs = self.root / "worker.runs"
        job_id = "9a" * 16
        payload = lan_bridge.build_job_payload(
            job_id=job_id,
            command=command_for(sys.executable, self.fixture, active, runs,
                                "5"),
            working_directory=os.fspath(workdir),
            timeout_seconds=1)
        lan_bridge.publish(str(queue / "jobs"), job_id,
                           lan_bridge.seal(payload, key))
        key_file = self.root / "key.bin"
        key_file.write_bytes(key)
        argv = ["--queue", os.fspath(queue), "--key-file",
                os.fspath(key_file), "--once"]
        with mock.patch.object(
                job_lifecycle.OwnedProcess, "SETTLE_SECONDS", 0.5):
            with mock.patch.object(
                    job_lifecycle, "_taskkill_tree",
                    return_value=subprocess.CompletedProcess([], 255)):
                first_exit = worker.main(argv)
        self.assertEqual(first_exit, 0)
        result = lan_bridge.open_envelope(
            (queue / "results" / f"{job_id}.json").read_bytes(),
            key, "result", job_id)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["exit_code"], 124)
        self.assertEqual(result["termination"], "timeout")
        self.assertEqual(
            runs.read_text(encoding="utf-8").splitlines(), ["run"])
        self.assertTrue(
            (queue / "claims" / f"{job_id}.json").is_file())
        self.assertTrue(
            (queue / "starts" / f"{job_id}.json").is_file())
        second_exit = worker.main(argv)
        self.assertEqual(second_exit, 0)
        self.assertEqual(
            runs.read_text(encoding="utf-8").splitlines(), ["run"])


if __name__ == "__main__":
    unittest.main()

