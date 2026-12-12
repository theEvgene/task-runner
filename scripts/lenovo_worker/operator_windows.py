"""Force-stop ownership for the Windows operator, not for individual jobs.

A role is created suspended inside a kill-on-close Job Object. Before any
role code runs, its recoverable identity is published under the state lock. Duplicate a non-inheritable handle into the role itself so
the object survives the launcher exit. Stop reopens the *same process*,
checks its creation time, executable, exact argv and membership in the
duplicated job, then terminates that object (including nested job trees).
Never fall back to taskkill/PID-only termination.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
import os
from pathlib import Path
import time

import job_tree
import operator_spawn as spawn
import proc
from operator_config import Refused, need

SCHEMA = "lenovo-operator-role/1"


class Windows:
    def __init__(self):
        need(os.name == "nt" and C.sizeof(C.c_void_p) == 8, "windows-x64-required")
        self.k = C.WinDLL("kernel32", use_last_error=True)
        self.s = C.WinDLL("shell32", use_last_error=True)
        H, D, B, P = W.HANDLE, W.DWORD, W.BOOL, C.c_void_p
        for lib, name, args, result in (
            (self.k, "OpenProcess", [D, B, D], H),
            (self.k, "GetCurrentProcess", [], H),
            (self.k, "CloseHandle", [H], B),
            (self.k, "WaitForSingleObject", [H, D], D),
            (self.k, "GetProcessTimes", [H, P, P, P, P], B),
            (self.k, "QueryFullProcessImageNameW", [H, D, W.LPWSTR, C.POINTER(D)], B),
            (self.k, "DuplicateHandle", [H, H, H, C.POINTER(H), D, B, D], B),
            (self.k, "IsProcessInJob", [H, H, C.POINTER(B)], B),
            (self.k, "QueryInformationJobObject", [H, C.c_int, P, D, P], B),
            (self.k, "LocalFree", [P], P),
            (self.s, "CommandLineToArgvW", [W.LPCWSTR, C.POINTER(C.c_int)], C.POINTER(W.LPWSTR)),
        ):
            f = getattr(lib, name)
            f.argtypes, f.restype = args, result
        spawn.configure(self.k)

    @contextmanager
    def process(self, pid):
        need(type(pid) is int and 0 < pid < 2**32 and pid != os.getpid(), "pid-invalid")
        handle = self.k.OpenProcess(0x1000 | 0x0040 | 0x100000, False, pid)
        if not handle:
            need(C.get_last_error() == 87, "process-unobservable")
            yield None
            return
        try:
            yield handle if self.alive(handle) else None
        finally:
            self.k.CloseHandle(handle)

    def alive(self, handle):
        status = self.k.WaitForSingleObject(handle, 0)
        need(status in (0, 258), "process-unobservable")
        return status == 258

    def created(self, handle):
        stamps = [W.FILETIME() for _ in range(4)]
        need(self.k.GetProcessTimes(handle, *(C.byref(s) for s in stamps)), "process-time-unavailable")
        return (int(stamps[0].dwHighDateTime) << 32) | int(stamps[0].dwLowDateTime)

    def image(self, handle):
        buf = C.create_unicode_buffer(32768)
        size = W.DWORD(len(buf))
        need(self.k.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)), "process-image-unavailable")
        return Path(buf.value)

    def argv(self, pid):
        line = proc.cmdline(pid)
        need(line, "command-line-unavailable")
        count = C.c_int()
        args = self.s.CommandLineToArgvW(line, C.byref(count))
        need(args, "command-line-unavailable")
        try:
            return [args[i] for i in range(count.value)]
        finally:
            self.k.LocalFree(C.cast(args, C.c_void_p))

    def duplicate(self, source, handle, target):
        out = W.HANDLE()
        need(self.k.DuplicateHandle(source, handle, target, C.byref(out), 0, False, 2),
             "job-handle-unavailable")
        need(out.value, "job-handle-unavailable")
        return out.value

    def members(self, job):
        # JobObjectBasicProcessIdList is two DWORDs followed by ULONG_PTRs.
        for capacity in (64, 256, 1024, 4096, 16384, 65536):
            buf = C.create_string_buffer(8 + capacity * C.sizeof(C.c_size_t))
            if not self.k.QueryInformationJobObject(job, 3, buf, len(buf), None):
                need(C.get_last_error() == 234, "job-members-unobservable")
                continue
            assigned, count = (W.DWORD * 2).from_buffer(buf)
            if count > capacity or assigned != count:
                continue
            return set((C.c_size_t * count).from_buffer(buf, 8))
        raise Refused("job-members-unobservable")

    def safe_job(self, job):
        limits = C.create_string_buffer(144)  # x64 extended limit information
        need(self.k.QueryInformationJobObject(job, 9, limits, len(limits), None),
             "job-limits-unverified")
        flags = W.DWORD.from_buffer(limits, 16).value
        need(flags & 0x2000 and not flags & (0x0800 | 0x1000), "job-limits-unverified")

    @contextmanager
    def verified(self, state_dir, role, spec):
        path = state_dir / (role + ".pid")
        marker = state_dir / (role + ".starting")
        record, incomplete, name = spawn.recover_marker(
            self, marker, path, spec, proc.read_pid_file(path))
        if record is None:
            need(not incomplete, "incomplete-start")
            yield "absent", None, None, None
            return
        pid = record["pid"]
        job = None
        try:
            with self.process(pid) as handle:
                if handle is None:
                    need(not incomplete, "incomplete-start")
                    yield "stale", pid, None, record
                    return
                identity = record.get("operator")
                need(isinstance(identity, dict) and identity.get("schema") in (SCHEMA, spawn.ROLE_SCHEMA),
                     "legacy-role-unverified")
                if identity["schema"] == spawn.ROLE_SCHEMA:
                    need(spawn.named_record(record, spec, identity.get("jobName")), "role-identity-mismatch")
                need(record.get("marker") == spec["marker"]
                     and record.get("command") == spec["command"]
                     and record.get("binding") == spec["binding"], "role-identity-mismatch")
                pending = (identity["schema"] == spawn.ROLE_SCHEMA and incomplete
                           and name == identity.get("jobName") and "jobHandle" not in identity)
                need(type(identity.get("created")) is int and identity["created"] == self.created(handle)
                     and (pending or spawn.valid_handle(identity.get("jobHandle"))), "process-identity-mismatch")
                need(self.image(handle).samefile(spec["command"][0])
                     and self.argv(pid) == spec["command"] and self.alive(handle), "foreign-command")
                if pending:
                    # PID is durable, but a crash may have interrupted the
                    # non-inheritable handle handoff. The matching journal
                    # names the exact job; still pin and verify the live root.
                    job = spawn.open_job(self.k, name, terminate=True)
                    need(job, "incomplete-start")
                else:
                    job = self.duplicate(handle, identity["jobHandle"], self.k.GetCurrentProcess())
                self.safe_job(job)
                inside = W.BOOL()
                members = self.members(job)
                need(self.k.IsProcessInJob(handle, job, C.byref(inside)) and inside.value
                     and pid in members and os.getpid() not in members and self.alive(handle)
                     and (not pending or members == {pid}),
                     "job-membership-unverified")
            # The verified job handle pins the target even if the root exits.
            # Release the process handle before waiting for job accounting.
            yield "running", pid, job, record
        finally:
            if job:
                self.k.CloseHandle(job)

    def inspect(self, state_dir, role, spec, revision):
        with self.verified(state_dir, role, spec) as (state, pid, _, record):
            if state == "running":
                # A verified role may still be suspended. Only Stop can
                # recover an interrupted start; never report it ready.
                need(not (state_dir / (role + ".starting")).exists(), "incomplete-start")
                need(record["operator"].get("revision") == revision, "role-revision-stale")
            return state, pid

    def start(self, state_dir, role, spec, cwd, revision):
        path = state_dir / (role + ".pid")
        marker = state_dir / (role + ".starting")
        # Recheck after the caller's all-role preflight, under its state lock.
        state, pid = self.inspect(state_dir, role, spec, revision)
        if state == "running":
            return {"state": "already-running", "pid": pid}
        if state == "stale":
            path.unlink()
        child = job = None
        completed = published = False
        try:
            try:
                with (state_dir / (role + ".log")).open("ab", buffering=0) as log:
                    name = spawn.new_name()
                    job = spawn.create_job(self.k, name)
                    spawn.publish(marker, spawn.journal(name, spec))
                    published = True
                    child = spawn.spawn(self.k, job, spec["command"], cwd, log)
            except (OSError, ValueError) as error:
                # A refusal before a returned child is recoverable only when
                # the newly created job is observed empty. Otherwise retain
                # the journal and let the owned job cleanup run.
                if published and child is None and not self.members(job):
                    need(not path.exists(), "role-record-appeared")
                    marker.unlink()
                if isinstance(error, Refused):
                    raise
                raise Refused("role-spawn-failed") from error
            handle, pid = child.hProcess, child.dwProcessId
            need(handle and self.alive(handle), "spawn-unverified")
            self.safe_job(job)
            need(self.members(job) == {pid}, "job-membership-unverified")
            identity = {"schema": spawn.ROLE_SCHEMA, "created": self.created(handle),
                        "jobName": name, "revision": revision}
            record = {"pid": pid, "marker": spec["marker"], "command": spec["command"],
                      "binding": spec["binding"], "operator": identity,
                      "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            # No role-owned job handle can survive launcher death before this
            # complete PID identity is atomically published.
            spawn.publish(path, record)
            remote = self.duplicate(self.k.GetCurrentProcess(), job, handle)
            spawn.publish(path, {**record, "operator": {**identity, "jobHandle": remote}}, record)
            need(self.k.ResumeThread(child.hThread) == 1, "role-resume-unverified")
            need(self.alive(handle), "role-exited")
            marker.unlink()
            completed = True
            return {"state": "started", "pid": pid}
        finally:
            if not completed and job:
                # Only this invocation's fresh, pinned job is a kill target.
                # Retain any uncertain journal for verified recovery.
                job_tree.terminate_job(job)
                if child is not None:
                    self.k.WaitForSingleObject(child.hProcess, 5000)
            if child is not None:
                self.k.CloseHandle(child.hThread)
                self.k.CloseHandle(child.hProcess)
            if job:
                job_tree.close_job(job)

    @staticmethod
    def retire_record(state_dir, role, record, *, termination_confirmed):
        # Called under the state lock after verified empty job readback or
        # observation of a matching managed root's exit/absence. No PID lookup.
        path = state_dir / (role + ".pid")
        need(proc.read_pid_file(path) == record, "role-record-changed")
        # Keep the identity record if interrupted-start marker cleanup fails.
        # Only the verified live-job path reaches here with a marker present.
        marker = state_dir / (role + ".starting")
        if marker.exists():
            need(termination_confirmed, "incomplete-start")
            if "jobHandle" not in record["operator"]:
                # An interrupted handoff needs its journal until the pending
                # PID record is gone. An empty named job is recoverable again.
                path.unlink()
                marker.unlink()
                return
            marker.unlink()
        path.unlink()

    def finish_stop(self, state_dir, role, record, pid, members, *, termination_confirmed=True):
        """Retire the record without inventing evidence of tree termination."""
        result = {"state": "stopped" if members else "already-stopped",
                  "pid": pid, "killedPids": sorted(members)}
        try:
            self.retire_record(state_dir, role, record, termination_confirmed=termination_confirmed)
        except Refused as error:
            reason = str(error)
        except (OSError, ValueError):
            reason = "role-record-retirement-unavailable"
        else:
            return result
        return {**result, "state": "partial", "reason": reason,
                "terminationConfirmed": termination_confirmed}

    def stop(self, state_dir, role, spec):
        with self.verified(state_dir, role, spec) as (state, pid, job, record):
            if state == "absent":
                return {"state": "not-recorded", "killedPids": []}
            if state == "stale":
                # A legacy/dead record cannot prove that its tree is gone.
                # A managed record's non-inherited, role-held kill-on-close
                # handle closes on role exit; no PID is touched in either case.
                identity = record.get("operator")
                need(isinstance(identity, dict) and identity.get("schema") in (SCHEMA, spawn.ROLE_SCHEMA)
                     and (identity["schema"] == SCHEMA or spawn.named_record(record, spec, identity.get("jobName")))
                     and type(identity.get("created")) is int and identity["created"] > 0
                     and type(identity.get("jobHandle")) is int and 0 < identity["jobHandle"] < 2**63
                     and record.get("marker") == spec["marker"]
                     and record.get("command") == spec["command"]
                     and record.get("binding") == spec["binding"], "legacy-tree-unverified")
                # The root is gone and the recorded role identity matches.
                # Retire its record now, before the PID can be reused. No
                # Job Object was read here, so do not claim empty-tree proof.
                return self.finish_stop(state_dir, role, record, pid, set(),
                                        termination_confirmed=False)
            before = self.members(job)
            need(os.getpid() not in before, "job-membership-unverified")
            if not before:
                return self.finish_stop(state_dir, role, record, pid, before)
            # A pinned job handle, not a mutable PID, is the kill target.
            need(job_tree.terminate_job(job), "job-termination-unverified")
            deadline = time.monotonic() + 5
            while self.members(job):
                need(time.monotonic() < deadline, "job-termination-unverified")
                time.sleep(0.05)
            return self.finish_stop(state_dir, role, record, pid, before)
