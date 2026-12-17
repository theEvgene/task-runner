"""Cross-process per-MR lock shared by manual writes and the auto-merge worker.

Two OS-level byte-range/flock lock files are used per MR: an ``auto`` lock for
the background worker and a ``manual`` priority lock for interactive writes.
The lock is released by the operating system if the holder crashes, so a stale
file on disk never blocks a future operation.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

MANUAL_WAIT_SECONDS = 120.0
WAIT_POLL_SECONDS = 0.01

_CONTENTION = {
    errno.EACCES,
    errno.EAGAIN,
    errno.EDEADLK,
    errno.EINTR,
    getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
}
_STATE = threading.local()


def _lock_root() -> Path:
    override = os.environ.get("T_GITLAB_AUTO_LOCK_DIR")
    if override:
        return Path(override)
    state_dir = os.environ.get("T_GITLAB_STATE_DIR")
    base = Path(state_dir) if state_dir else (Path.home() / ".config" / "task-runner")
    return base / "auto-locks"


def _normalize_url(url: Any) -> str:
    text = str(url or "")
    try:
        from .models import parse_mr_url

        return str(parse_mr_url(text)["url"])
    except Exception:
        return text.strip().rstrip("/")


def _key(url: Any) -> str:
    return hashlib.sha256(_normalize_url(url).encode("utf-8")).hexdigest()


def _paths(url: Any) -> tuple[Path, Path]:
    root = _lock_root()
    digest = _key(url)
    return root / f"{digest}.manual.lock", root / f"{digest}.auto.lock"


def _held() -> dict[tuple[str, str], int]:
    held = getattr(_STATE, "held", None)
    if held is None:
        held = {}
        _STATE.held = held
    return held


def _open_lock(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(os.fspath(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    except OSError:
        pass
    return fd


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in _CONTENTION or getattr(exc, "winerror", None) in (33, 36):
            return False
        return False


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _close(fd: int | None) -> None:
    if fd is None:
        return
    try:
        _unlock(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _acquire_nonblocking(path: Path) -> int | None:
    fd = _open_lock(path)
    if _try_lock(fd):
        return fd
    try:
        os.close(fd)
    except OSError:
        pass
    return None


def _acquire_blocking(path: Path, timeout: float | None) -> int | None:
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    fd = _open_lock(path)
    while True:
        if _try_lock(fd):
            return fd
        if deadline is not None and time.monotonic() >= deadline:
            try:
                os.close(fd)
            except OSError:
                pass
            return None
        time.sleep(WAIT_POLL_SECONDS)


def _manual_free(manual_path: Path) -> bool:
    fd = _acquire_nonblocking(manual_path)
    if fd is None:
        return False
    _close(fd)
    return True


def manual_waiting(url: str) -> bool:
    """True when a manual operation holds or is waiting for the MR lock."""
    manual_path, _ = _paths(url)
    return not _manual_free(manual_path)


@contextlib.contextmanager
def mr_lock(url: str, manual: bool = False) -> Iterator[bool]:
    """Lock one MR across processes; yield True only when the lock is held.

    Manual acquisitions take the priority marker first and wait for any active
    automatic operation to finish. Automatic acquisitions are non-blocking and
    yield False when a manual operation is active or waiting, or when another
    automatic worker already owns the MR.
    """
    norm = _normalize_url(url)
    key = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    manual_path, auto_path = _paths(url)
    held = _held()

    if manual:
        manual_key = (key, "manual")
        auto_key = (key, "auto")
        depth = held.get(manual_key, 0)
        if depth > 0:
            held[manual_key] = depth + 1
            try:
                yield True
            finally:
                held[manual_key] = depth
                if held[manual_key] <= 0:
                    held.pop(manual_key, None)
            return
        if held.get(auto_key, 0) > 0:
            yield False
            return
        manual_fd = _acquire_blocking(manual_path, MANUAL_WAIT_SECONDS)
        if manual_fd is None:
            yield False
            return
        auto_fd = _acquire_blocking(auto_path, MANUAL_WAIT_SECONDS)
        if auto_fd is None:
            _close(manual_fd)
            yield False
            return
        held[manual_key] = 1
        try:
            yield True
        finally:
            held.pop(manual_key, None)
            _close(auto_fd)
            _close(manual_fd)
        return

    auto_key = (key, "auto")
    manual_key = (key, "manual")
    if held.get(manual_key, 0) > 0:
        yield False
        return
    depth = held.get(auto_key, 0)
    if depth > 0:
        if manual_waiting(url):
            yield False
            return
        held[auto_key] = depth + 1
        try:
            yield True
        finally:
            held[auto_key] = depth
            if held[auto_key] <= 0:
                held.pop(auto_key, None)
        return
    if not _manual_free(manual_path):
        yield False
        return
    auto_fd = _acquire_nonblocking(auto_path)
    if auto_fd is None:
        yield False
        return
    if not _manual_free(manual_path):
        _close(auto_fd)
        yield False
        return
    held[auto_key] = 1
    try:
        yield True
    finally:
        held.pop(auto_key, None)
        _close(auto_fd)
