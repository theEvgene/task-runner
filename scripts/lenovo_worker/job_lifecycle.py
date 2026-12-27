"""Owned subprocess trees and authenticated resource helpers."""

from __future__ import annotations

import codecs
import io
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import job_tree
from job_tree import TreeTerminationUnknown


def resource_identity(working_directory: str) -> str:
    return "working-directory:" + os.path.normcase(
        os.fspath(Path(working_directory).resolve()))


_PATH_CLAIM_PREFIXES = ("working-directory:", "file:")
_CAPACITY_CLAIM_PREFIX = "capacity:"


def _path_claims(resources: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(item, item.split(":", 1)[1]) for item in resources
            if item.startswith(_PATH_CLAIM_PREFIXES)]


def _exclusive(resources: tuple[str, ...]) -> tuple[str, ...]:
    # A configured ``capacity:`` claim is a shared quota, not an exclusive
    # owner: the reservation referee counts live holders against the
    # explicitly configured limit at publish time.
    return tuple(item for item in resources
                 if not item.startswith(_CAPACITY_CLAIM_PREFIX))


def overlapping_resources(left: tuple[str, ...],
                          right: tuple[str, ...]) -> list[str]:
    """Canonical ``left`` tokens that conflict with ``right``.

    The global fallback overlaps everything. Every other claim is
    exclusive and is compared as an exact token or as a path containment
    either way round, so one worktree and its nested worktree collide.
    ``capacity:`` claims are shared quotas and never conflict here.
    """

    if "exclusive:global" in left or "exclusive:global" in right:
        return ["exclusive:global"]
    exclusive_left = _exclusive(left)
    exclusive_right = _exclusive(right)
    right_tokens = set(exclusive_right)
    conflicts = {item for item in exclusive_left if item in right_tokens}
    right_paths = _path_claims(exclusive_right)
    for token, first in _path_claims(exclusive_left):
        for _, second in right_paths:
            try:
                common = os.path.commonpath((first, second))
            except (OSError, ValueError):
                continue
            if os.path.normcase(common) in {
                    os.path.normcase(first), os.path.normcase(second)}:
                conflicts.add(token)
                break
    return sorted(conflicts)


def resources_overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Authenticated resource sets overlap; global fallback overlaps all."""

    return bool(overlapping_resources(left, right))


_TASKKILL_ALREADY_GONE = (128, 255)


def _timeout_stream_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _taskkill_tree(pid: int, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=timeout, check=False)


def _windows_job_members(handle: int | None) -> set[int] | None:
    """Live PIDs in a Windows Job Object, or None when unobservable.

    An empty set is proof that no member process remains; None is never
    proof of termination.
    """

    if os.name != "nt" or handle is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.c_void_p]
        kernel32.QueryInformationJobObject.restype = ctypes.c_bool
        for capacity in (64, 256, 1024, 4096, 16384, 65536):
            buffer = ctypes.create_string_buffer(
                8 + capacity * ctypes.sizeof(ctypes.c_size_t))
            if not kernel32.QueryInformationJobObject(
                    handle, 3, buffer, len(buffer), None):
                if ctypes.get_last_error() == 234:  # ERROR_MORE_DATA
                    continue
                return None
            assigned, count = (wintypes.DWORD * 2).from_buffer(buffer)
            if count > capacity or assigned != count:
                continue
            if count == 0:
                return set()
            return set((ctypes.c_size_t * count).from_buffer(buffer, 8))
        return None
    except Exception:
        return None


class OwnedProcess:
    """One subprocess tree whose lifecycle is independent of its neighbors."""

    SETTLE_SECONDS = 3.0

    def __init__(self, command: str, working_directory: str) -> None:
        self.output_limit = 65536
        self._readers: list[threading.Thread] = []
        self._finished = queue.Queue()
        self._prefixes = ["", ""]
        self._pending = 0
        self._read_error: Exception | None = None
        self.command = command
        self.working_directory = working_directory
        self.process: subprocess.Popen[str] | None = None
        self._job: int | None = None

    def _close_job(self) -> None:
        handle, self._job = self._job, None
        job_tree.close_job(handle)

    def start(self, on_start=None) -> None:
        """Spawn the owned tree without running command code uncontained.

        Windows: the child is created suspended, assigned to a
        kill-on-close Job Object, durably recorded by ``on_start``, and
        only then resumed. Any failure before the resume terminates and
        reaps the still-suspended child, so no command side effect can
        happen outside the ownership boundary.

        POSIX: the process group/session is established by setsid before
        exec, so ownership precedes command code by construction.
        """

        options: dict = {
            "shell": True, "cwd": self.working_directory,
            "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL, "text": True,
            "encoding": "utf-8", "errors": "replace",
        }
        if os.name == "nt":
            options["creationflags"] = (
                job_tree.CREATE_NEW_PROCESS_GROUP
                | job_tree.CREATE_SUSPENDED)
        else:
            options["start_new_session"] = True
        self.process = subprocess.Popen(self.command, **options)
        if os.name == "nt":
            self._job = job_tree.contain(int(self.process.pid))
            if self._job is None:
                self._abort_unstarted()
                raise TreeTerminationUnknown(
                    "job-object containment unavailable; "
                    "child tree unproven")
            if on_start is not None:
                try:
                    on_start(int(self.process.pid))
                except TreeTerminationUnknown:
                    self._abort_unstarted()
                    raise
                except Exception as error:
                    self._abort_unstarted()
                    raise TreeTerminationUnknown(
                        f"start record unproven ({error})") from error
            if not job_tree.resume_process(int(self.process.pid)):
                self._abort_unstarted()
                raise TreeTerminationUnknown(
                    "suspended child could not be resumed; "
                    "execution unproven")
        elif on_start is not None:
            try:
                on_start(int(self.process.pid))
            except TreeTerminationUnknown:
                raise
            except Exception as error:
                try:
                    self.stop()
                except TreeTerminationUnknown:
                    raise
                except Exception:
                    pass
                raise TreeTerminationUnknown(
                    f"start record unproven ({error})") from error

    def _drain(self, index, stream) -> None:
        # read1 returns short writes even when a descendant holds the pipe.
        # Match TextIOWrapper decoding across split UTF-8 and CRLF pairs.
        # Keep a sentinel character for the receipt's strict > comparison.
        error = None
        try:
            with stream:
                decoder = io.IncrementalNewlineDecoder(
                    codecs.getincrementaldecoder("utf-8")("replace"), True)
                while True:
                    data = stream.buffer.read1(32768)
                    remaining = self.output_limit + 1 - len(self._prefixes[index])
                    if remaining > 0:
                        chunk = decoder.decode(data, final=not data)
                        self._prefixes[index] += chunk[:remaining]
                    if not data:
                        break
        except Exception as exc:
            error = exc
        finally:
            self._finished.put(error)

    def _collect(self, timeout: float, *, stopping: bool = False) -> tuple[str, str]:
        proc = self.process
        assert proc is not None
        deadline = time.monotonic() + timeout
        # A timeout leaves the same readers draining until stop proves
        # termination. Never start a competing read on either pipe.
        if not self._readers and self._read_error is None:
            for index, stream in enumerate((proc.stdout, proc.stderr)):
                if stream is None:
                    continue
                try:
                    reader = threading.Thread(
                        target=self._drain, args=(index, stream), daemon=True)
                    reader.start()
                except Exception as error:
                    self._read_error = error
                    self._abandon_pipes()
                    if not stopping:
                        raise
                    break
                self._readers.append(reader)
                self._pending += 1
        while self._pending:
            try:
                remaining = max(0, deadline - time.monotonic())
                error = self._finished.get(timeout=remaining)
            except queue.Empty:
                raise subprocess.TimeoutExpired(
                    self.command, timeout, *self._prefixes) from None
            self._pending -= 1
            if error is not None:
                self._read_error = error
                if not stopping:
                    raise TreeTerminationUnknown("output read failed") from error
        for reader in self._readers:
            reader.join()
        proc.wait(timeout=max(0, deadline - time.monotonic()))
        return self._prefixes[0], self._prefixes[1]

    def wait(self, timeout_seconds: float) -> tuple[str, str, int]:
        if self.process is None:
            raise RuntimeError("process not started")
        try:
            stdout, stderr = self._collect(timeout_seconds)
        except subprocess.TimeoutExpired:
            raise
        except Exception as error:
            # Post-spawn I/O failure: the child may still own its
            # resources, so its output is unprovable. Kill the tree and
            # report unknown instead of sealing a terminal error.
            try:
                self.stop()
            except TreeTerminationUnknown:
                raise
            except Exception:
                pass
            raise TreeTerminationUnknown(
                "lifecycle I/O failed after spawn; outcome unproven"
            ) from error
        return stdout or "", stderr or "", int(self.process.returncode)

    def settle_tree(self) -> None:
        """Prove no descendant survives a normal exit (kill stragglers).

        Raises TreeTerminationUnknown when containment or termination is
        unproven, or when a descendant survives the bound. Never seals a
        terminal result on unproven containment.
        """

        try:
            if self.process is not None:
                if os.name == "nt":
                    if self._job is None:
                        raise TreeTerminationUnknown(
                            "job-object containment unproven; "
                            "terminal result refused")
                    if not job_tree.terminate_job(self._job):
                        try:
                            job_tree.reap_descendants(
                                int(self.process.pid), self.SETTLE_SECONDS)
                        except Exception:
                            pass
                        raise TreeTerminationUnknown(
                            "job-object termination unproven; "
                            "terminal result refused")
                job_tree.reap_descendants(
                    int(self.process.pid), self.SETTLE_SECONDS)
        finally:
            self._close_job()

    def _abandon_pipes(self) -> None:
        assert self.process is not None
        # Closing a TextIOWrapper from another thread can block behind
        # its read lock. Active readers own and close their own handles.
        for stream in (self.process.stdout, self.process.stderr)[len(self._readers):]:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _abort_unstarted(self) -> None:
        """Terminate and reap a child whose command code never ran."""

        proc = self.process
        assert proc is not None
        try:
            if self._job is not None:
                job_tree.terminate_job(self._job)
        except Exception:
            pass
        finally:
            self._close_job()
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=self.SETTLE_SECONDS)
        except Exception:
            self._abandon_pipes()
            try:
                proc.wait(timeout=self.SETTLE_SECONDS)
            except Exception:
                pass

    def _job_members(self) -> set[int] | None:
        if self._job is None:
            return None
        return _windows_job_members(self._job)

    def _prove_job_empty(self, deadline: float) -> bool:
        while True:
            members = self._job_members()
            if members is not None and not members:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def _terminate_and_prove_job(self) -> bool:
        if self._job is None:
            return False
        deadline = time.monotonic() + self.SETTLE_SECONDS
        if job_tree.terminate_job(self._job):
            return self._prove_job_empty(deadline)
        # A concurrent child exit can make TerminateJobObject fail on an
        # already-empty job, or the job can empty during taskkill. Only an
        # observed empty member list proves that no process remains; allow
        # a brief window for the concurrent exit to become observable.
        empty_deadline = min(deadline, time.monotonic() + 0.25)
        return self._prove_job_empty(empty_deadline)

    def stop(self) -> tuple[str, str, int, str | None]:
        """Stop the complete tree, or raise promptly without claiming terminal."""

        if self.process is None:
            raise RuntimeError("process not started")
        proc = self.process
        if proc.poll() is None:
            if os.name == "nt":
                try:
                    killed = _taskkill_tree(
                        int(proc.pid), self.SETTLE_SECONDS)
                except subprocess.TimeoutExpired:
                    # The taskkill helper timed out; the Job Object remains
                    # the authoritative containment and is proved below.
                    pass
                except (OSError, subprocess.SubprocessError) as error:
                    self._abandon_pipes()
                    raise TreeTerminationUnknown(
                        "taskkill tree termination was not observed") from error
                else:
                    if killed.returncode not in (
                            0, *_TASKKILL_ALREADY_GONE):
                        # 128/255 mean the child may have exited on its own
                        # after poll() and before/during taskkill; those are
                        # resolved by proving the Job Object empty below.
                        self._abandon_pipes()
                        raise TreeTerminationUnknown(
                            "taskkill tree termination failed "
                            f"({killed.returncode})")
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as error:
                    self._abandon_pipes()
                    raise TreeTerminationUnknown(
                        "process-group termination was not observed") from error
        if os.name == "nt":
            if self._job is None:
                # No proven containment: a detached survivor may outlive
                # taskkill /T. Stay unknown instead of claiming terminal.
                self._abandon_pipes()
                raise TreeTerminationUnknown(
                    "job-object containment unproven; "
                    "terminal result refused")
            # Job members include detached grandchildren that taskkill /T
            # cannot reach; terminate them before collecting output, and
            # require observed emptiness rather than trusting taskkill's
            # race-prone exit status.
            if not self._terminate_and_prove_job():
                self._abandon_pipes()
                raise TreeTerminationUnknown(
                    "job-object termination unproven; "
                    "terminal result refused")
        self._close_job()
        try:
            stdout, stderr = self._collect(self.SETTLE_SECONDS, stopping=True)
        except subprocess.TimeoutExpired as error:
            # The tree kill is already proven above; a settle timeout is
            # still terminal only if the root actually exited and no
            # descendant survives it.
            partial_out = _timeout_stream_text(error.output)
            partial_err = _timeout_stream_text(error.stderr)
            self._abandon_pipes()
            code = proc.poll()
            if code is None:
                try:
                    code = proc.wait(timeout=self.SETTLE_SECONDS)
                except (subprocess.TimeoutExpired, OSError):
                    code = None
            if code is None:
                raise TreeTerminationUnknown(
                    "terminated tree did not settle within the bound") from error
            try:
                job_tree.reap_descendants(
                    int(proc.pid), self.SETTLE_SECONDS)
            except TreeTerminationUnknown:
                raise
            stdout, stderr = partial_out, partial_err
        else:
            # The tree kill above must leave no detached survivor behind.
            job_tree.reap_descendants(int(proc.pid), self.SETTLE_SECONDS)
        if self._read_error is not None:
            raise TreeTerminationUnknown("output read failed") from self._read_error
        code = int(proc.returncode)
        signal_name = None
        if os.name != "nt" and code < 0:
            try:
                signal_name = signal.Signals(-code).name
            except ValueError:
                signal_name = f"signal-{code}"
        return stdout or "", stderr or "", code, signal_name


def execute(command: str, working_directory: str, timeout_seconds: int,
            output_limit: int, on_start=None) -> dict:
    # Single execution contract: never run longer than the cap, measured
    # from spawn. Queue waiting happened before this call and consumed
    # nothing. Smaller requested timeouts pass through unchanged.
    effective_timeout = timeout_seconds
    if isinstance(effective_timeout, bool):
        raise ValueError("timeout_seconds must be int")
    effective_timeout = min(int(effective_timeout), 600)
    if effective_timeout < 1:
        raise ValueError("timeout_seconds out of range")
    started = time.monotonic()
    owned = OwnedProcess(command, working_directory)
    # The start hook is part of the ownership boundary: on Windows it
    # runs after containment but before the suspended child is resumed;
    # a hook failure terminates the still-suspended child and seals
    # nothing.
    owned.output_limit = output_limit
    owned.start(on_start)
    waiting = time.monotonic()
    stages = {"process_setup_ms": int((waiting - started) * 1000)}
    try:
        stdout, stderr, code = owned.wait(effective_timeout)
    except subprocess.TimeoutExpired:
        stages["process_wait_ms"] = int((time.monotonic() - waiting) * 1000)
        stdout, stderr, process_code, signal_name = owned.stop()
        detail = f"timed out on the worker after {effective_timeout}s"
        if stderr:
            detail += "\n" + stderr
        return {
            "status": "error", "exit_code": 124,
            "process_exit_code": process_code, "termination": "timeout",
            "signal": signal_name, "stdout": stdout[:output_limit],
            "stderr": detail[:output_limit], "timed_out": True,
            "output_truncated": (len(stdout) > output_limit
                                 or len(detail) > output_limit),
            **stages, "elapsed_seconds": time.monotonic() - started,
        }
    # A normal shell exit seals nothing until the whole tree is proven
    # absent; a detached survivor is killed here, or the job stays
    # owned/unknown instead of sealing a false success.
    stages["process_wait_ms"] = int((time.monotonic() - waiting) * 1000)
    owned.settle_tree()
    return {
        "status": "ok" if code == 0 else "error", "exit_code": code,
        "process_exit_code": code, "termination": "exit", "signal": None,
        "stdout": stdout[:output_limit], "stderr": stderr[:output_limit],
        "timed_out": False,
        "output_truncated": (len(stdout) > output_limit
                             or len(stderr) > output_limit),
        **stages, "elapsed_seconds": time.monotonic() - started,
    }
