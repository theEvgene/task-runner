"""Regression tests for native Win32 process inspection in lenovo_worker.proc."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from lenovo_worker import proc


class ProcNativeWin32Tests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "native Win32 process read runs on Windows")
    def test_native_is_alive_and_cmdline_without_subprocess_fallback(self) -> None:
        token = "task-runner-native-cmdline-probe-9f8e7d"
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", token],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with mock.patch.object(
                proc.subprocess,
                "run",
                side_effect=AssertionError("subprocess fallback must not be called"),
            ):
                self.assertTrue(proc.is_alive(child.pid))
                if ctypes.sizeof(ctypes.c_void_p) == 8:
                    cmd = proc.cmdline(child.pid)
                    self.assertIsNotNone(cmd)
                    self.assertIn(token, cmd)
        finally:
            child.terminate()
            child.wait(timeout=10)

        with mock.patch.object(
            proc.subprocess,
            "run",
            side_effect=AssertionError("subprocess fallback must not be called"),
        ):
            self.assertFalse(proc.is_alive(child.pid))

    @unittest.skipUnless(os.name == "nt", "Win32 pointer size check runs on Windows")
    def test_nt_cmdline_returns_none_on_32bit_python(self) -> None:
        with mock.patch.object(ctypes, "sizeof", return_value=4):
            self.assertIsNone(proc._nt_cmdline(os.getpid()))

    def test_is_alive_falls_back_to_tasklist_when_native_returns_none(self) -> None:
        fake = subprocess.CompletedProcess(
            args=["tasklist"], returncode=0, stdout='"python.exe","4242","Console","1","10,000 K"\n', stderr=""
        )
        with (
            mock.patch.object(proc.os, "name", "nt"),
            mock.patch.object(proc, "_nt_is_alive", return_value=None),
            mock.patch.object(proc.subprocess, "run", return_value=fake) as run_mock,
        ):
            self.assertTrue(proc.is_alive(4242))
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(run_mock.call_args.args[0][0], "tasklist")

    def test_cmdline_falls_back_to_powershell_when_native_returns_none(self) -> None:
        fake = subprocess.CompletedProcess(
            args=["powershell"], returncode=0, stdout="python.exe worker.py --queue q1\n", stderr=""
        )
        with (
            mock.patch.object(proc.os, "name", "nt"),
            mock.patch.object(proc, "_nt_cmdline", return_value=None),
            mock.patch.object(proc.subprocess, "run", return_value=fake) as run_mock,
        ):
            self.assertEqual(proc.cmdline(4242), "python.exe worker.py --queue q1")
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(run_mock.call_args.args[0][0], "powershell")

    @unittest.skipUnless(os.name == "nt", "WinDLL is Windows-only")
    def test_nt_is_alive_closes_handle_on_wait_failure(self) -> None:
        fake_k32 = mock.MagicMock()
        fake_k32.OpenProcess.return_value = 12345
        fake_k32.WaitForSingleObject.return_value = 0xFFFFFFFF
        with mock.patch.object(ctypes, "WinDLL", return_value=fake_k32):
            self.assertIsNone(proc._nt_is_alive(4242))
        fake_k32.CloseHandle.assert_called_once_with(12345)

    @unittest.skipUnless(os.name == "nt", "native Win32 process read runs on Windows")
    def test_native_is_alive_false_for_process_exiting_with_259(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(259)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child.wait(timeout=10)
        with mock.patch.object(
            proc.subprocess,
            "run",
            side_effect=AssertionError("subprocess fallback must not be called"),
        ):
            self.assertFalse(proc.is_alive(child.pid))

    @unittest.skipUnless(
        os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8,
        "64-bit Windows only",
    )
    def test_nt_cmdline_closes_handle_on_ntquery_failure(self) -> None:
        fake_k32 = mock.MagicMock()
        fake_k32.OpenProcess.return_value = 67890
        fake_ntdll = mock.MagicMock()
        fake_ntdll.NtQueryInformationProcess.return_value = 0xC0000005
        with (
            mock.patch.object(ctypes, "WinDLL", return_value=fake_k32),
            mock.patch.object(ctypes.windll, "ntdll", fake_ntdll, create=True),
        ):
            self.assertIsNone(proc._nt_cmdline(4242))
        fake_k32.CloseHandle.assert_called_once_with(67890)


if __name__ == "__main__":
    unittest.main()
