"""Narrow native Task Scheduler boundary for the one-shot rollout restart."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import subprocess
import sys

from operator_config import need

TASK_PS = Path(__file__).resolve().parent / "rollout-task.ps1"


def native_schedule(ticket):
    need(os.name == "nt", "windows-scheduler-required")
    data = {k: ticket[k] for k in ("token", "checkout", "notBefore", "expiresAt")}
    data["python"] = str(Path(sys.executable).resolve(strict=True))
    run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(TASK_PS)],
                         input=json.dumps(data), capture_output=True, text=True, encoding="utf-8", timeout=20)
    need(run.returncode == 0, "restart-scheduling-unverified")
    return json.loads(run.stdout)


def independent():
    """Never request a breakaway; refuse if the scheduler did not provide independence."""
    need(os.name == "nt", "windows-scheduler-required")
    k = C.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = W.HANDLE
    k.IsProcessInJob.argtypes = [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)]
    k.IsProcessInJob.restype = W.BOOL
    inside = W.BOOL()
    need(k.IsProcessInJob(k.GetCurrentProcess(), None, C.byref(inside)) and not inside.value,
         "restart-not-independent")


