"""One state lock for both legacy launch and queue-set start/stop.

The persistent OS-locked guard serializes claims and stale-lock recovery.
The existing directory/owner record also protects against a live legacy
launcher. Never infer absence from an old timestamp or a failed PID query.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import time
from typing import BinaryIO

import reasons

LOCK_NAME = ".launch.lock"
GUARD_NAME = ".launch.guard"


@dataclass(frozen=True)
class Lease:
    path: Path
    guard: BinaryIO
    owner: bytes


def owner_absent(pid: object) -> bool:
    if type(pid) is not int or not 0 < pid < 2**32 or pid == os.getpid():
        return False
    try:
        if os.name == "nt":
            import ctypes as C
            from ctypes import wintypes as W

            kernel = C.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
            kernel.OpenProcess.restype = W.HANDLE
            kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
            kernel.WaitForSingleObject.restype = W.DWORD
            kernel.CloseHandle.argtypes = [W.HANDLE]
            kernel.CloseHandle.restype = W.BOOL
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return C.get_last_error() == 87  # no such process
            try:
                return kernel.WaitForSingleObject(handle, 0) == 0
            finally:
                kernel.CloseHandle(handle)
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError, ValueError):
        pass
    return False


def plain_path(path, mode):
    info = path.lstat()
    return mode(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & 0x400)  # reparse point


def remove_record(lock, expected):
    owner = lock / "owner.json"
    if (not plain_path(lock, stat.S_ISDIR) or not plain_path(owner, stat.S_ISREG)
            or {p.name for p in lock.iterdir()} != {owner.name}
            or owner.read_bytes() != expected):
        raise reasons.Refusal("launch-busy", "launch lock owner is unverified")
    owner.unlink()
    lock.rmdir()


def reap_dead_owner(lock):
    try:
        owner = lock / "owner.json"
        if (not plain_path(lock, stat.S_ISDIR) or not plain_path(owner, stat.S_ISREG)
                or owner.stat().st_size > 4096):
            return False
        raw = owner.read_bytes()
        data = json.loads(raw)
        if (not isinstance(data, dict) or not isinstance(data.get("started"), str)
                or not data["started"] or not owner_absent(data.get("pid"))):
            return False
        remove_record(lock, raw)
        return True
    except (OSError, ValueError, reasons.Refusal):
        return False


def try_claim(state_dir):
    # Never unlink the guard: a second opener must lock the same file.
    guard_path = state_dir / GUARD_NAME
    try:
        if not plain_path(guard_path, stat.S_ISREG):
            raise reasons.Refusal("launch-busy", "launch guard is unverified")
    except FileNotFoundError:
        pass
    guard = guard_path.open("a+b", buffering=0)
    try:
        guard.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        lock = state_dir / LOCK_NAME
        try:
            lock.mkdir()
        except FileExistsError:
            if not reap_dead_owner(lock):
                return None
            lock.mkdir()
        owner = json.dumps({"pid": os.getpid(), "started": datetime.now(
            timezone.utc).isoformat(timespec="seconds")}).encode("utf-8")
        # Failure to persist ownership must never allow spawning.
        with (lock / "owner.json").open("xb") as out:
            out.write(owner)
        lease = Lease(lock, guard, owner)
        guard = None
        return lease
    finally:
        if guard is not None:
            guard.close()


def acquire(state_dir: Path, *, immediate=False) -> Lease:
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        wait = float(os.environ.get("TASK_RUNNER_LAUNCH_LOCK_WAIT_S", "20"))
    except ValueError:
        wait = 20.0
    wait = min(max(wait, 0.0), 120.0) if math.isfinite(wait) else 20.0
    deadline = time.monotonic() + (0 if immediate else wait)
    while True:
        lease = try_claim(state_dir)
        if lease is not None:
            return lease
        if time.monotonic() >= deadline:
            raise reasons.Refusal("launch-busy", "another launch is in progress or its owner is unverified")
        time.sleep(0.2)


def release(lease: Lease) -> None:
    try:
        remove_record(lease.path, lease.owner)
    finally:
        # The OS also closes this non-inheritable handle on launcher crash.
        lease.guard.close()
