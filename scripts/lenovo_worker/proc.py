"""Process helpers for the Lenovo single-shortcut launcher (stdlib only).

One owner per pid file: the launcher writes ``{"pid", "marker", "started",
"command", "binding"}`` atomically (exclusive create) and never kills
anything. A pid file that names a dead process, a foreign command line, or a
different marker is ambiguous: the caller must refuse, never guess, never
kill, never replace.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _nt_is_alive(pid: int) -> bool | None:
    """Fast native Windows liveness check via OpenProcess(SYNCHRONIZE) + WaitForSingleObject(0)."""
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    handle = k32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        # ERROR_ACCESS_DENIED (5) means the process exists but is protected.
        if err == 5:
            return True
        if err == 87:  # ERROR_INVALID_PARAMETER: no such process
            return False
        return None
    try:
        res = k32.WaitForSingleObject(handle, 0)
        if res == WAIT_TIMEOUT:
            return True
        if res == WAIT_OBJECT_0:
            return False
        return None
    finally:
        k32.CloseHandle(handle)


def _nt_cmdline(pid: int) -> str | None:
    """Fast native Windows command line read via NtQueryInformationProcess (no WMI/PowerShell)."""
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.windll.ntdll
    handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return None
    try:
        class _PBI(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p),
                ("Reserved3", ctypes.c_void_p),
            ]

        pbi = _PBI()
        ret_len = wintypes.ULONG(0)
        if ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)) != 0:
            return None
        if not pbi.PebBaseAddress:
            return None

        def _read(addr: int, size: int) -> bytes | None:
            buf = ctypes.create_string_buffer(size)
            read = ctypes.c_size_t(0)
            if not k32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(read)):
                return None
            return buf.raw[: read.value] if read.value == size else None

        # On 64-bit Windows: PEB+0x20 = ProcessParameters, ProcessParameters+0x70 = UNICODE_STRING CommandLine
        pp_raw = _read(pbi.PebBaseAddress + 0x20, 8)
        if not pp_raw:
            return None
        pp_addr = int.from_bytes(pp_raw, "little")
        if not pp_addr:
            return None
        ustr_raw = _read(pp_addr + 0x70, 16)
        if not ustr_raw:
            return None
        byte_len = int.from_bytes(ustr_raw[0:2], "little")
        buf_addr = int.from_bytes(ustr_raw[8:16], "little")
        if not byte_len or not buf_addr or byte_len > 65536:
            return None
        cmd_raw = _read(buf_addr, byte_len)
        if not cmd_raw:
            return None
        return cmd_raw.decode("utf-16-le", "replace").strip() or None
    except Exception:
        return None
    finally:
        k32.CloseHandle(handle)


def is_alive(pid: int) -> bool:
    """True when a process with this pid exists (no signal is sent)."""

    if type(pid) is not int or pid <= 0:
        return False
    try:
        if os.name == "nt":
            fast = _nt_is_alive(pid)
            if fast is not None:
                return fast
            # tasklist exits 0 and lists the row when the pid exists.
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, errors="replace", timeout=15, check=False,
            )
            return proc.returncode == 0 and f'"{pid}"' in (proc.stdout or "")
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def cmdline(pid: int) -> str | None:
    """The command line of a process, or None when it cannot be proven."""

    if type(pid) is not int or pid <= 0:
        return None
    try:
        if os.name == "nt":
            fast = _nt_cmdline(pid)
            if fast is not None:
                return fast
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' | "
                 "Select-Object -ExpandProperty CommandLine)"],
                capture_output=True, text=True, errors="replace", timeout=30, check=False,
            )
            text = (proc.stdout or "").strip()
            return text or None
        data = Path(f"/proc/{pid}/cmdline").read_bytes()
        return data.replace(b"\0", b" ").decode("utf-8", "replace").strip() or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def read_pid_file(path: Path) -> dict | None:
    """Parse a launcher pid file; None when absent. Raises on corrupt content."""

    import json

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict) or type(data.get("pid")) is not int:
        raise ValueError(f"corrupt pid file: {path}")
    return data


def write_pid_file(path: Path, pid: int, marker: str, started: str,
                   extra: dict | None = None) -> None:
    """Exclusive create; raises FileExistsError when another owner won.

    ``extra`` carries the identity the next launch must match exactly
    (full command array plus configuration binding such as queue/key);
    it is stored verbatim and never interpreted here.
    """

    import json

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"pid": pid, "marker": marker, "started": started}
    if extra:
        record.update(dict(extra))
    payload = (json.dumps(record) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)


def spawn_detached(command: list[str], log_path: Path,
                   cwd: Path | None = None) -> int:
    """Start a daemon child with output to a log file; return its pid.

    The child inherits no secrets: callers pass paths only, never content.
    ``cwd`` is only ever a caller-verified local absolute directory.
    """

    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "ab", buffering=0)
    try:
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            proc = subprocess.Popen([str(p) for p in command],
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    cwd=None if cwd is None else str(cwd),
                                    creationflags=flags, close_fds=True)
        else:
            proc = subprocess.Popen([str(p) for p in command],
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    cwd=None if cwd is None else str(cwd),
                                    start_new_session=True, close_fds=True)
        return int(proc.pid)
    finally:
        try:
            handle.close()
        except OSError:
            pass


def python_executable() -> str:
    return sys.executable


def role_identities(config: dict, *, worker_dir: Path, queue: Path,
                    key_file: Path, shared: Path | None = None,
                    trash: Path | None = None, key_format: str | None = None,
                    worker_cwd: Path | None = None) -> dict:
    """Effective marker/command/binding identity for both launcher roles.

    One source for the launcher's spawn specs and the screen's pid checks.
    A custom ``workerCommand``/``cleanerCommand`` in ``config`` wins; the
    defaults match the launcher's documented spawn exactly. ``binding_subset``
    is the part of the identity a read-only screen must compare.
    """

    worker_dir = Path(worker_dir)
    key_format = str(key_format if key_format is not None
                     else config.get("keyFormat", "raw"))
    python = str(config.get("python") or python_executable())
    worker_marker = str(config.get("workerMarker")
                        or (worker_dir / "worker.py").name)
    cleaner_marker = str(config.get("cleanerMarker") or "cleaner.py")
    shared_text = "" if shared is None else str(shared)
    trash_text = "" if trash is None else str(trash)
    worker_cmd = [str(p) for p in config.get("workerCommand", [])] or [
        python, str(worker_dir / "worker.py"), "--queue", str(queue),
        "--key-file", str(key_file), "--key-format", key_format,
        "--shared", shared_text, "--poll", str(config.get("workerPoll", 5))]
    cleaner_cmd = [str(p) for p in config.get("cleanerCommand", [])] or [
        python, str(worker_dir / "cleaner.py"), "--shared", shared_text,
        "--queue-dir", str(queue), "--trash-dir", trash_text,
        "--interval", str(config.get("cleanerInterval", 300))]
    cwd_binding = str(worker_cwd) if worker_cwd is not None else ""
    worker_binding = {"queue": str(queue), "key_file": str(key_file),
                      "cwd": cwd_binding}
    cleaner_binding = {"cwd": cwd_binding}
    cleaner_subset: dict = {}
    if shared is not None:
        cleaner_binding["shared"] = shared_text
        cleaner_subset["shared"] = shared_text
    if trash is not None:
        cleaner_binding["trash_dir"] = trash_text
        cleaner_subset["trash_dir"] = trash_text
    return {
        "worker": {"marker": worker_marker, "command": worker_cmd,
                   "binding": worker_binding,
                   "binding_subset": {"queue": str(queue),
                                      "key_file": str(key_file)}},
        "cleaner": {"marker": cleaner_marker, "command": cleaner_cmd,
                    "binding": cleaner_binding,
                    "binding_subset": cleaner_subset},
    }


def _role_result(state: str, code: str, pid: int | None, detail: str) -> dict:
    return {"state": state, "code": code, "pid": pid, "detail": detail}


def inspect_role(state_dir: Path, role: str, *, marker: str,
                 command: list[str] | None = None,
                 binding: dict | None = None,
                 binding_subset: dict | None = None) -> dict:
    """Classify one pid file without spawning, killing or writing anything.

    ``running`` needs a live pid, a matching modern identity and a command
    line that proves the effective marker. Everything else is ``absent``
    (no record), ``stale`` (provably dead) or ``ambiguous``; refusal details
    name the role and the state file, never a command or a path.
    """

    if (state_dir / f"{role}.starting").exists():
        return _role_result(
            "ambiguous", "incomplete-start", None,
            f"ambiguous {role} state (incomplete start); verify the role "
            f"before removing {role}.starting in stateDir")
    try:
        existing = read_pid_file(state_dir / f"{role}.pid")
    except (ValueError, OSError):
        return _role_result(
            "ambiguous", "corrupt-pid", None,
            f"ambiguous {role} state (corrupt pid file); verify no {role} "
            f"runs, then remove {role}.pid in stateDir")
    if existing is None:
        return _role_result("absent", "no-pid", None,
                            "no pid record: role not started here")
    pid = existing.get("pid")
    alive = type(pid) is int and pid > 0 and is_alive(pid)
    recorded_cmd = existing.get("command")
    recorded_binding = existing.get("binding")
    if (not isinstance(recorded_cmd, list)
            or any(not isinstance(part, str) for part in recorded_cmd)
            or not isinstance(recorded_binding, dict)):
        if alive:
            return _role_result(
                "ambiguous", "legacy-format", pid,
                f"ambiguous {role} state (unrecognized pid format, possibly "
                f"written by an older launcher); verify no {role} runs, "
                f"then remove {role}.pid in stateDir")
        return _role_result(
            "stale", "legacy-format", pid,
            f"stale record (pid {pid} dead; unrecognized pid format): "
            f"role not active")
    mismatch = bool(marker) and existing.get("marker") != marker
    if command is not None and recorded_cmd != [str(part) for part in command]:
        mismatch = True
    if binding is not None and recorded_binding != dict(binding):
        mismatch = True
    for key, value in (binding_subset or {}).items():
        if recorded_binding.get(key) != value:
            mismatch = True
    if mismatch:
        if alive:
            return _role_result(
                "ambiguous", "identity-mismatch", pid,
                f"ambiguous {role} state (config changed under a recorded "
                f"process); verify, then remove {role}.pid in stateDir")
        return _role_result(
            "stale", "identity-mismatch", pid,
            f"stale record (pid {pid} dead; config changed): role not active")
    if not alive:
        return _role_result(
            "stale", "dead-pid", pid,
            f"stale record (pid {pid} dead): role not active")
    line = cmdline(pid) or ""
    if not line:
        return _role_result(
            "ambiguous", "cmdline-unprovable", pid,
            f"ambiguous {role} state (pid {pid} runs but its command line "
            f"cannot be proven); verify no {role} runs, then remove "
            f"{role}.pid in stateDir")
    tokens = []
    if command is not None:
        command_text = " ".join(str(part) for part in command)
        tokens = [str(value) for value in (binding or {}).values()
                  if value and str(value) in command_text]
    if (marker and marker not in line) or any(token not in line
                                              for token in tokens):
        return _role_result(
            "ambiguous", "foreign-command", pid,
            f"ambiguous {role} state (pid {pid} runs foreign command); "
            f"refusing to touch it")
    return _role_result("running", "ok", pid,
                        f"pid {pid} alive with a matching command line")
