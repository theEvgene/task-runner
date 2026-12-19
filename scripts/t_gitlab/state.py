"""Persistent operation journal for crash/timeout reconciliation without duplicate writes."""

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
from .models import EXIT_INCOMPLETE, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError, parse_mr_url, redact_secrets, valid_note_id, validate_op_id

STATE_FILE_NAME = "t-gitlab-state.json"


def discussion_request_intact(record: dict[str, Any]) -> bool:
    if record.get("command") != "discussions":
        return True
    params = record.get("params")
    digest = record.get("request_digest")
    return isinstance(params, dict) and (digest is None or digest == compute_op_request_digest("discussions", params))


def cached_discussion_read(record: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    if record.get("command") != "discussions":
        return None
    if not discussion_request_intact(record):
        raise TGitlabError("op_id_request_mismatch", "Saved discussion request does not match its digest", exit_code=EXIT_INVALID)
    params = record["params"]
    result = record.get("result")
    if not (params.get("note_id") or params.get("discussion_id")) or not isinstance(result, dict):
        return None
    summary = record.get("result_summary") or {}
    code = summary.get("exit_code", EXIT_OK if result.get("ok") is True else None)
    if code in (EXIT_OK, EXIT_INCOMPLETE):
        return {**result, "resumed": True}, code
    return None


def completed_result(record: dict[str, Any]) -> dict[str, Any]:
    """Present verified replies saved by older CLI versions in the current format."""
    saved = record.get("result")
    if not isinstance(saved, dict):
        raise TGitlabError("reply_identity_unconfirmed", "Saved result is not an object", exit_code=EXIT_UNKNOWN_MUTATION)
    result = dict(saved)
    if record.get("command") == "reply":
        if "op_id" in result and result["op_id"] != record.get("op_id"):
            raise TGitlabError("reply_identity_unconfirmed", "Reply receipt identifies a different operation", exit_code=EXIT_UNKNOWN_MUTATION)
        params = record.get("params") or {}
        receipt_url = result.get("mr_url")
        requested_url = params.get("url")
        if not isinstance(receipt_url, str) or not isinstance(requested_url, str):
            raise TGitlabError("reply_identity_unconfirmed", "Reply request and receipt must each identify the MR", exit_code=EXIT_UNKNOWN_MUTATION)
        try:
            canonical = parse_mr_url(receipt_url)["url"]
            requested = parse_mr_url(requested_url)["url"]
        except TGitlabError as exc:
            raise TGitlabError("reply_identity_unconfirmed", "Saved reply lacks a valid MR URL", exit_code=EXIT_UNKNOWN_MUTATION) from exc
        if canonical != requested:
            raise TGitlabError("reply_identity_unconfirmed", "Reply receipt identifies a different MR", exit_code=EXIT_UNKNOWN_MUTATION)
        discussion_id = params.get("discussion_id")
        if result.get("command") != "reply" or (discussion_id is not None and result.get("discussion_id") != discussion_id):
            raise TGitlabError("reply_identity_unconfirmed", "Reply receipt identifies a different operation or discussion", exit_code=EXIT_UNKNOWN_MUTATION)
        if result.get("ok") is not True:
            raise TGitlabError("reply_identity_unconfirmed", "Reply receipt does not confirm success", exit_code=EXIT_UNKNOWN_MUTATION)
        if params.get("plan") is True:
            if result.get("planned") is True and not result.get("verified") and "note_id" not in result and "note_url" not in result:
                return result
            raise TGitlabError("reply_identity_unconfirmed", "Expected a reply plan receipt", exit_code=EXIT_UNKNOWN_MUTATION)
        note_id = result.get("note_id")
        if result.get("planned", False) is not False or result.get("verified") is not True or not valid_note_id(note_id):
            raise TGitlabError("reply_identity_unconfirmed", "Expected a verified reply write receipt with a valid note ID", exit_code=EXIT_UNKNOWN_MUTATION)
        # Older reconcilers inferred authorship from the text of a newly seen note.
        journal = record.get("pre_write")
        proofs = [source["acknowledged_note_id"] for source in (journal, result)
                  if isinstance(source, dict) and "acknowledged_note_id" in source]
        if (result.get("reconciled") and not proofs) or any(
            not valid_note_id(proof) or proof != note_id for proof in proofs
        ):
            raise TGitlabError("reply_identity_unconfirmed", "Reply ID is not supported by its POST acknowledgement", exit_code=EXIT_UNKNOWN_MUTATION)
        result["acknowledged_note_id"] = note_id
        result["note_url"] = f"{canonical}#note_{note_id}"
    return result


STATE_LOCK_NAME = ".t-gitlab-state.lock"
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
        raise TGitlabError(
            "state_lock_error",
            f"State lock failed at {lock_path}: {exc}",
            exit_code=EXIT_INVALID,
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
    """Serialize both intra-process threads and independent OS processes on lock_path."""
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
            raise TGitlabError(
                "state_lock_error",
                f"Cannot open state lock {resolved}: {exc}",
                exit_code=EXIT_INVALID,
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
                    raise TGitlabError(
                        "state_lock_error",
                        f"Timed out waiting for state lock {resolved}",
                        exit_code=EXIT_INVALID,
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
    if explicit:
        return Path(explicit)
    env_dir = os.environ.get("T_GITLAB_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".config" / "task-runner"


def generate_op_id(prefix: str = "op") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def request_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


PROFILE_IDENTITY_MARKER = "<profile:sha256>"
TRANSFER_INPUT_IDENTITY_MARKER = "<transfer-input:sha256>"


def canonical_request_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Bind verified bytes to requests, not host-local paths or transport fields.

    Dell stages identical profiles and transfer-review snapshots at different
    absolute paths for the Lenovo worker. Request identity must therefore use
    the verified digests, so same-op recovery still matches after staging.
    """
    clean = {
        k: v for k, v in (params or {}).items()
        if k != "op_id" and k not in ("input_file_dell", "input_file_prestaged")
    }
    if isinstance(clean.get("profile_sha256"), str) and clean.get("profile_file"):
        clean["profile_file"] = PROFILE_IDENTITY_MARKER
    if isinstance(clean.get("input_sha256"), str) and clean.get("input_file"):
        clean["input_file"] = TRANSFER_INPUT_IDENTITY_MARKER
    return clean


def compute_op_request_digest(command: str, params: dict[str, Any]) -> str:
    """Compute canonical SHA-256 over command, parameters, and local image bytes if present."""
    clean_params = canonical_request_params(params)
    extra: dict[str, Any] = {}
    img = clean_params.get("image_file")
    if isinstance(img, str) and img.strip():
        try:
            p = Path(img)
            if p.is_file():
                extra["image_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            pass
    return request_digest({"command": command, "params": clean_params, **extra})


def operation_matches_request(existing: dict[str, Any], command: str, params: dict[str, Any]) -> bool:
    """Return False when an existing op record belongs to a different command or request payload."""
    existing_cmd = existing.get("command")
    if existing_cmd and str(existing_cmd) != command:
        return False
    digest = compute_op_request_digest(command, params)
    stored_digest = existing.get("request_digest")
    if not discussion_request_intact(existing):
        return False
    if stored_digest:
        if str(stored_digest) == digest:
            return True
        if command != "discussions" or not isinstance(existing.get("params"), dict):
            return False
    if isinstance(existing.get("params"), dict):
        clean_params = canonical_request_params(params)
        stored_params = canonical_request_params(existing["params"])
        if command == "discussions":
            for values in (clean_params, stored_params):
                for key in ("discussion_id", "note_id"):
                    if values.get(key) is None:
                        values.pop(key, None)
                for key in ("include_system", "include_non_resolvable"):
                    if values.get(key) is False:
                        values.pop(key, None)
                note = values.get("note_id")
                if valid_note_id(note) and note < 10**19:
                    values["note_id"] = str(note)
        return stored_params == clean_params
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _apply_fields(current: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    updated = dict(current)
    for key, value in fields.items():
        if isinstance(value, str):
            updated[key] = redact_secrets(value)
        else:
            updated[key] = value
    return updated


class StateStore:
    """Locked, atomic JSON store keyed by op_id."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.dir = resolve_state_dir(state_dir)
        self.path = self.dir / STATE_FILE_NAME
        self.lock_path = self.dir / STATE_LOCK_NAME

    @contextlib.contextmanager
    def operation_lock(self, op_id: str, wait_seconds: float = LOCK_WAIT_SECONDS):
        """Hold per-op lock across check-reserve-publish so concurrent callers cannot duplicate."""
        clean_id = validate_op_id(op_id)
        op_hash = hashlib.sha256(clean_id.encode("utf-8")).hexdigest()[:24]
        yield_lock = self.dir / f".op-{op_hash}.lock"
        with _acquire_file_lock(yield_lock, wait_seconds=wait_seconds):
            yield

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": STATE_SCHEMA_VERSION, "operations": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TGitlabError(
                "state_unreadable",
                f"Cannot read state file {self.path}: {exc}",
                exit_code=EXIT_INVALID,
                hint="Inspect or repair the state JSON file before continuing",
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("operations"), dict):
            raise TGitlabError(
                "state_malformed",
                f"Malformed state file schema at {self.path}",
                exit_code=EXIT_INVALID,
            )
        return data

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=".t-gitlab-state-", suffix=".tmp", dir=str(self.dir))
        except OSError as exc:
            raise TGitlabError(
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
            raise TGitlabError(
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
            return {"schema": STATE_SCHEMA_VERSION, "operations": {}}
        with _acquire_file_lock(self.lock_path):
            return self._load_unlocked()

    def save(self, data: dict[str, Any]) -> None:
        with _acquire_file_lock(self.lock_path):
            self._save_unlocked(data)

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
        """Atomically read-modify-write one operation entry under the OS/thread state lock."""
        clean_id = validate_op_id(op_id)
        with _acquire_file_lock(self.lock_path):
            data = self._load_unlocked()
            existing_raw = data["operations"].get(clean_id)
            existing = dict(existing_raw) if isinstance(existing_raw, dict) else None
            updated = mutator(dict(existing) if existing is not None else None)
            if updated is None:
                return existing
            record = _apply_fields(
                {"op_id": clean_id, "created_at": (existing or {}).get("created_at") or _now_iso()},
                updated,
            )
            record["op_id"] = clean_id
            record.setdefault("created_at", _now_iso())
            record["updated_at"] = _now_iso()
            data["schema"] = STATE_SCHEMA_VERSION
            data["operations"][clean_id] = record
            self._save_unlocked(data)
            return dict(record)

    def upsert_operation(self, op_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        result = self.transition(
            op_id,
            lambda cur: {**(cur or {}), **fields},
        )
        return result or {}
