"""Narrow native Task Scheduler boundary for the one-shot rollout restart."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import subprocess
import sys

import operator_spawn
import proc
from operator_config import need, Refused

TASK_PS = Path(__file__).resolve().parent / "rollout-task.ps1"
ROLE_SCHEMA = "lenovo-operator-role/2"
ROLES = ("worker", "cleaner")
QUERY = 0x0004


def native_schedule(ticket):
    need(os.name == "nt", "windows-scheduler-required")
    data = {k: ticket[k] for k in ("token", "checkout", "notBefore", "expiresAt")}
    data["python"] = str(Path(sys.executable).resolve(strict=True))
    run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(TASK_PS)],
                         input=json.dumps(data), capture_output=True, text=True, encoding="utf-8", timeout=20)
    need(run.returncode == 0, "restart-scheduling-unverified")
    return json.loads(run.stdout)


def worker_jobs(configs):
    """Named role Job Objects that a restart must prove it is outside of.

    Task Scheduler already runs every action inside a scheduler-owned Job
    Object, so only the configured workers' own jobs matter: those are the
    ones Stop terminates. A live role record must prove its exact named job;
    anything unreadable or legacy refuses instead of guessing.
    """
    jobs = {}
    for config in configs.values():
        state = Path(config["stateDir"])
        for role in ROLES:
            try:
                record = proc.read_pid_file(state / (role + ".pid"))
            except (OSError, ValueError) as error:
                raise Refused("restart-not-independent") from error
            if record is None:
                continue
            identity = record.get("operator")
            need(isinstance(identity, dict) and identity.get("schema") == ROLE_SCHEMA
                 and operator_spawn.valid_name(identity.get("jobName"))
                 and type(record.get("pid")) is int and 0 < record["pid"] < 2**32,
                 "restart-not-independent")
            jobs[identity["jobName"]] = record["pid"]
    return jobs


def _api():
    need(os.name == "nt", "windows-scheduler-required")
    k = C.WinDLL("kernel32", use_last_error=True)
    H, D, P, B = W.HANDLE, W.DWORD, C.c_void_p, W.BOOL
    for name, args, result in (
        ("GetCurrentProcess", [], H),
        ("IsProcessInJob", [H, H, C.POINTER(B)], B),
        ("OpenJobObjectW", [D, B, W.LPCWSTR], H),
        ("QueryInformationJobObject", [H, C.c_int, P, D, P], B),
        ("CloseHandle", [H], B),
    ):
        f = getattr(k, name)
        f.argtypes, f.restype = args, result
    return k


def members(k, job):
    """Current member PIDs of a job; an unverifiable read is a refusal."""
    # JobObjectBasicProcessIdList is two DWORDs followed by ULONG_PTRs.
    for capacity in (256, 4096, 65536):
        buf = C.create_string_buffer(8 + capacity * C.sizeof(C.c_size_t))
        if k.QueryInformationJobObject(job, 3, buf, len(buf), None):
            assigned, count = (W.DWORD * 2).from_buffer(buf)
            if count <= capacity and assigned == count:
                return set((C.c_size_t * count).from_buffer(buf, 8))
    raise Refused("restart-not-independent")


def independent(configs):
    """Refuse unless this process is outside every recorded worker Job Object.

    Windows 11 runs a Task Scheduler action inside a scheduler-owned Job
    Object, so "in no job" is not independence. Membership in a configured
    worker's own job is the only containment that lets the Stop kill this
    restart. Every descendant of a job member is itself in that job (these
    jobs never grant breakaway), so the membership test also covers the
    original worker's process tree. Never request a breakaway.
    """
    need(os.name == "nt", "windows-scheduler-required")
    jobs = worker_jobs(configs)
    k = _api()
    current = os.getpid()
    for name, root_pid in jobs.items():
        job = k.OpenJobObjectW(QUERY, False, name)
        if not job:
            # ERROR_FILE_NOT_FOUND is a destroyed job: it contains nothing.
            need(C.get_last_error() == 2, "restart-not-independent")
            continue
        try:
            pid_list = members(k, job)
            inside = W.BOOL()
            need(root_pid in pid_list and current not in pid_list
                 and k.IsProcessInJob(k.GetCurrentProcess(), job, C.byref(inside))
                 and not inside.value, "restart-not-independent")
        finally:
            k.CloseHandle(job)
