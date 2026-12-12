"""Windows x64 creation-time containment for operator roles only."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

import proc

from operator_config import Refused, need

H, P, U32 = W.HANDLE, C.c_void_p, C.c_uint32


class StartupInfo(C.Structure):
    _fields_ = [("cb", U32), ("lpReserved", P), ("lpDesktop", P), ("lpTitle", P),
                *[(name, U32) for name in ("dwX", "dwY", "dwXSize", "dwYSize",
                    "dwXCountChars", "dwYCountChars", "dwFillAttribute", "dwFlags")],
                ("wShowWindow", C.c_uint16), ("cbReserved2", C.c_uint16),
                ("lpReserved2", P), ("hStdInput", H), ("hStdOutput", H), ("hStdError", H)]


class StartupInfoEx(C.Structure):
    _fields_ = [("startup", StartupInfo), ("attributes", P)]


class ProcessInfo(C.Structure):
    _fields_ = [("hProcess", H), ("hThread", H), ("dwProcessId", U32), ("dwThreadId", U32)]


def configure(k):
    need((C.sizeof(StartupInfo), C.sizeof(StartupInfoEx), C.sizeof(ProcessInfo)) ==
         (104, 112, 24), "windows-spawn-abi-unavailable")
    D, B, S = W.DWORD, W.BOOL, C.c_size_t
    for name, args, result in (
        ("CreateJobObjectW", [P, W.LPCWSTR], H),
        ("OpenJobObjectW", [D, B, W.LPCWSTR], H),
        ("SetInformationJobObject", [H, C.c_int, P, D], B),
        ("InitializeProcThreadAttributeList", [P, D, D, C.POINTER(S)], B),
        ("UpdateProcThreadAttribute", [P, D, S, P, S, P, P], B),
        ("DeleteProcThreadAttributeList", [P], None),
        ("CreateProcessW", [W.LPCWSTR, W.LPWSTR, P, P, B, D, P, W.LPCWSTR,
                            C.POINTER(StartupInfoEx), C.POINTER(ProcessInfo)], B),
        ("ResumeThread", [H], D),
    ):
        f = getattr(k, name)
        f.argtypes, f.restype = args, result


def create_job(k, name):
    C.set_last_error(0)
    job = k.CreateJobObjectW(None, name)
    need(job, "role-job-containment-unavailable")
    try:
        need(C.get_last_error() != 183, "role-job-name-collision")
        limits = C.create_string_buffer(144)
        U32.from_buffer(limits, 16).value = 0x2000  # KILL_ON_JOB_CLOSE, no breakaway
        need(k.SetInformationJobObject(job, 9, limits, len(limits)),
             "role-job-containment-unavailable")
    except BaseException:
        k.CloseHandle(job)
        raise
    return job


def open_job(k, name, *, terminate=False):
    job = k.OpenJobObjectW(0x0004 | (0x0008 if terminate else 0), False, name)
    if not job:
        need(C.get_last_error() == 2, "incomplete-job-unobservable")
    return job


def spawn(k, job, command, cwd, log):
    """Return the exact suspended process and primary-thread handles to the caller.

    The job is already armed. Only duplicated stdin/stdout handles are inherited;
    in particular the new process does not yet hold a job handle of its own.
    """
    import msvcrt

    with ExitStack() as stack:
        null = stack.enter_context(open(os.devnull, "rb"))
        current = k.GetCurrentProcess()
        handles = []
        for stream in (null, log):
            out = H()
            need(k.DuplicateHandle(current, msvcrt.get_osfhandle(stream.fileno()),
                                   current, C.byref(out), 0, True, 2) and out.value,
                 "role-spawn-failed")
            stack.callback(k.CloseHandle, out.value)
            handles.append(out.value)
        size = C.c_size_t()
        ok = k.InitializeProcThreadAttributeList(None, 2, 0, C.byref(size))
        need(not ok and C.get_last_error() == 122 and size.value, "role-spawn-failed")
        storage = C.create_string_buffer(size.value)
        need(k.InitializeProcThreadAttributeList(storage, 2, 0, C.byref(size)),
             "role-spawn-failed")
        # Attribute values and buffer remain alive until DeleteAttributeList.
        inherit = (H * 2)(*handles)
        jobs = (H * 1)(job)
        stack.callback(k.DeleteProcThreadAttributeList, storage)
        for attr, values in ((0x00020002, inherit), (0x0002000D, jobs)):
            need(k.UpdateProcThreadAttribute(storage, 0, attr, values, C.sizeof(values),
                                             None, None), "role-spawn-failed")
        info = StartupInfoEx()
        info.startup.cb = C.sizeof(info)
        info.startup.dwFlags = 0x100  # STARTF_USESTDHANDLES
        info.startup.hStdInput, info.startup.hStdOutput = handles
        info.startup.hStdError = handles[1]
        info.attributes = C.cast(storage, P)
        child = ProcessInfo()
        line = C.create_unicode_buffer(subprocess.list2cmdline(command))
        # EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | NEW_PROCESS_GROUP | DETACHED_PROCESS
        need(k.CreateProcessW(command[0], line, None, None, True, 0x0008020C,
                              None, str(cwd), C.byref(info), C.byref(child)),
             "role-spawn-failed")
        return child


ROLE_SCHEMA = "lenovo-operator-role/2"
START_SCHEMA = "lenovo-operator-start/1"
JOB_PREFIX = "Global\\task-runner-operator-"


def new_name():
    return JOB_PREFIX + uuid.uuid4().hex


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(re.escape(JOB_PREFIX) + r"[0-9a-f]{32}", name)


def journal(name, spec):
    return {"schema": START_SCHEMA, "jobName": name, "marker": spec["marker"],
            "command": spec["command"], "binding": spec["binding"]}


def publish(path, data, previous=None):
    """Publish complete JSON under the state lock, not a partially written PID."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp",
                                     delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write((json.dumps(data) + "\n").encode("utf-8"))
        except BaseException:
            out.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if previous is None:
            need(not path.exists(), "role-record-appeared")
        else:
            need(proc.read_pid_file(path) == previous, "role-record-changed")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def valid_handle(value):
    return type(value) is int and 0 < value < 2**63


def named_record(record, spec, name):
    identity = record.get("operator")
    return (isinstance(identity, dict) and identity.get("schema") == ROLE_SCHEMA
            and identity.get("jobName") == name and valid_name(name)
            and type(record.get("pid")) is int and 0 < record["pid"] < 2**32
            and type(identity.get("created")) is int and identity["created"] > 0
            and ("jobHandle" not in identity or valid_handle(identity["jobHandle"]))
            and all(record.get(key) == spec[key] for key in ("marker", "command", "binding")))


def recover_marker(api, marker, path, spec, record):
    """Read/recover only a matching creation-time job under the caller's lock.

    Before PID publication only the launcher holds a job handle; no role code
    can run. After publication the journal also identifies a pending handoff.
    Legacy empty/malformed markers have no such proof and must not be retired.
    """
    try:
        raw = marker.read_bytes()
    except FileNotFoundError:
        return record, False, None
    if not raw:
        return record, True, None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise Refused("incomplete-start") from error
    name = data.get("jobName") if isinstance(data, dict) else None
    need(valid_name(name) and data == journal(name, spec), "incomplete-start")
    need(record is None or named_record(record, spec, name), "role-identity-mismatch")
    job = open_job(api.k, name)
    if job:
        try:
            api.safe_job(job)
            empty = not api.members(job)
        finally:
            api.k.CloseHandle(job)
    else:
        # Only ERROR_FILE_NOT_FOUND is absence, not an inaccessible job.
        # The uniquely named kill-on-close job no longer exists.
        empty = True
    if not empty:
        return record, True, name
    need(marker.read_bytes() == raw and proc.read_pid_file(path) == record,
         "role-record-changed")
    # With no surviving job, retire the record first. A crash here leaves the
    # recoverable journal, not an unbound pending record.
    if record is not None:
        path.unlink()
    marker.unlink()
    return None, False, None
