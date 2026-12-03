"""Target-isolated, locked atomic JSON operation journal for idempotency & recovery."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from . import STATE_SCHEMA_VERSION
from .models import EXIT_CONFLICT, EXIT_INVALID, TLanError, redact_secrets, validate_op_id, validate_target_name

STATE_FILE_NAME = "t-lan-state.json"
STATE_LOCK_NAME = ".t-lan-state.lock"
LOCK_WAIT_SECONDS = 10.0
LOCK_POLL_SECONDS = 0.01
REPLACE_RETRY_COUNT = 8
REPLACE_RETRY_DELAY = 0.02

_LOCK_CONTENTION = {
    errno.EACCES,
    errno.EAGAIN,
    errno.EDEADLK,
    errno.EINTR,
    getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
}

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCAL = threading.local()


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def _depth_map() -> dict[Path, int]:
    depths = getattr(_THREAD_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCAL.depths = depths
    return depths


def _try_os_lock(fd: int, lock_path: Path) -> bool:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _LOCK_CONTENTION:
            return False
        raise TLanError(
            "state_lock_error",
            f"State lock failed at {lock_path}: {exc}",
            exit_code=EXIT_CONFLICT,
        ) from exc
    return True


def _os_unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def _acquire_file_lock(lock_path: Path, wait_seconds: float = LOCK_WAIT_SECONDS):
    resolved = lock_path.resolve()
    tlock = _get_thread_lock(resolved)
    with tlock:
        depths = _depth_map()
        depth = depths.get(resolved, 0)
        if depth > 0:
            depths[resolved] = depth + 1
            try:
                yield
            finally:
                depths[resolved] = depth
            return
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(os.fspath(resolved), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise TLanError(
                "state_lock_error",
                f"Cannot open state lock {resolved}: {exc}",
                exit_code=EXIT_CONFLICT,
            ) from exc

        deadline = time.monotonic() + max(0.1, float(wait_seconds))
        try:
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"\0")
                except OSError:
                    pass
            while not _try_os_lock(fd, resolved):
                if time.monotonic() >= deadline:
                    raise TLanError(
                        "state_lock_error",
                        f"Timed out waiting for state lock {resolved}",
                        exit_code=EXIT_CONFLICT,
                    )
                time.sleep(LOCK_POLL_SECONDS)
            depths[resolved] = 1
            try:
                yield
            finally:
                depths.pop(resolved, None)
                _os_unlock(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def resolve_state_dir(explicit: str | Path | None = None) -> Path:
    configured = explicit or os.environ.get("T_LAN_STATE_DIR")
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise TLanError(
                "invalid_state_dir",
                "The operation state directory must be an absolute path",
                exit_code=EXIT_INVALID,
            )
        return path
    return Path.home() / ".config" / "task-runner" / "t-lan-state"


def generate_op_id(prefix: str = "op") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def request_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_request_digest(command: str, target: str, params: dict[str, Any]) -> str:
    clean_params = {k: v for k, v in (params or {}).items() if k != "op_id"}
    return request_digest({"command": command, "target": target, "params": clean_params})


def operation_matches_request(
    existing: dict[str, Any],
    command: str,
    target: str,
    params: dict[str, Any],
) -> bool:
    if existing.get("target") and str(existing["target"]) != target:
        return False
    if existing.get("command") and str(existing["command"]) != command:
        return False
    digest = compute_request_digest(command, target, params)
    stored_digest = existing.get("request_digest")
    if stored_digest:
        return str(stored_digest) == digest
    return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    return value


class StateStore:
    """Target-isolated locked atomic JSON store keyed by op_id."""

    def __init__(self, state_dir: str | Path | None = None, *, target: str = "default") -> None:
        self.root_dir = resolve_state_dir(state_dir)
        self.target = validate_target_name(target)
        self.dir = self.root_dir / "targets" / self.target
        self.path = self.dir / STATE_FILE_NAME
        self.lock_path = self.dir / STATE_LOCK_NAME

    @contextlib.contextmanager
    def operation_lock(self, op_id: str, wait_seconds: float = LOCK_WAIT_SECONDS):
        clean_id = validate_op_id(op_id)
        op_hash = hashlib.sha256(clean_id.encode("utf-8")).hexdigest()[:24]
        yield_lock = self.dir / f".op-{op_hash}.lock"
        with _acquire_file_lock(yield_lock, wait_seconds=wait_seconds):
            yield

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": STATE_SCHEMA_VERSION, "target": self.target, "operations": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TLanError(
                "state_unreadable",
                f"Cannot read state file {self.path}: {exc}",
                exit_code=EXIT_INVALID,
                hint="Inspect or repair the target state JSON file before continuing",
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("operations"), dict):
            raise TLanError(
                "state_malformed",
                f"Malformed state file schema at {self.path}",
                exit_code=EXIT_INVALID,
            )
        return data

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=".t-lan-state-", suffix=".tmp", dir=str(self.dir))
        except OSError as exc:
            raise TLanError(
                "state_unwritable",
                f"Cannot write state file {self.path}: {exc}",
                exit_code=EXIT_INVALID,
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(REPLACE_RETRY_COUNT):
                try:
                    os.replace(tmp_name, self.path)
                    break
                except PermissionError:
                    if attempt == REPLACE_RETRY_COUNT - 1:
                        raise
                    time.sleep(REPLACE_RETRY_DELAY * (attempt + 1))
        except OSError as exc:
            raise TLanError(
                "state_unwritable",
                f"Cannot replace state file {self.path}: {exc}",
                exit_code=EXIT_INVALID,
            ) from exc
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": STATE_SCHEMA_VERSION, "target": self.target, "operations": {}}
        with _acquire_file_lock(self.lock_path):
            return self._load_unlocked()

    def get_operation(self, op_id: str) -> dict[str, Any] | None:
        clean_id = validate_op_id(op_id)
        data = self.load()
        entry = data["operations"].get(clean_id)
        return dict(entry) if isinstance(entry, dict) else None

    def transition(
        self,
        op_id: str,
        mutator: Callable[[dict[str, Any] | None], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        clean_id = validate_op_id(op_id)
        with _acquire_file_lock(self.lock_path):
            data = self._load_unlocked()
            existing_raw = data["operations"].get(clean_id)
            existing = dict(existing_raw) if isinstance(existing_raw, dict) else None
            updated = mutator(dict(existing) if existing is not None else None)
            if updated is None:
                return existing
            record = _redact_obj(
                {"op_id": clean_id, "target": self.target, "created_at": (existing or {}).get("created_at") or _now_iso(), **updated}
            )
            record["op_id"] = clean_id
            record["target"] = self.target
            record.setdefault("created_at", _now_iso())
            record["updated_at"] = _now_iso()
            data["schema"] = STATE_SCHEMA_VERSION
            data["target"] = self.target
            data["operations"][clean_id] = record
            self._save_unlocked(data)
            return dict(record)

    def upsert_operation(self, op_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        res = self.transition(op_id, lambda cur: {**(cur or {}), **fields})
        return res or {}


def find_op_other_targets(state_dir: str | Path | None, current_target: str, op_id: str) -> list[str]:
    """Read-only scan of other target journals to detect cross-target misuse without touching them."""
    root = resolve_state_dir(state_dir) / "targets"
    if not root.is_dir():
        return []
    hits: list[str] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name == current_target:
            continue
        state_path = entry / STATE_FILE_NAME
        if not state_path.is_file():
            continue
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(raw, dict) and isinstance(raw.get("operations"), dict) and op_id in raw["operations"]:
            hits.append(entry.name)
    return hits
