"""SQLite-backed state for the Lenovo GitLab auto-merge worker.

The store is deliberately small and additive: rows are JSON documents keyed by
MR URL, configuration is one JSON document, and history is append-only up to a
bounded retention window. Every write runs inside an immediate SQLite
transaction so read-modify-write updates from threads or separate processes do
not lose fields.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

ABSENT_TTL_SECONDS = 604800
HISTORY_PER_URL_MAX = 200
HISTORY_TOTAL_MAX = 2000

CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "project": "",
    "target_branch": "",
    "observe_only": False,
    "resolve_discussions": False,
    "user_id": 0,
}

ROW_DEFAULTS: dict[str, Any] = {
    "excluded": False,
    "status": "new",
    "absent_since": None,
    "sha": None,
    "pending": None,
}

UNPAUSE_REASONS = frozenset((
    "unexpected_snapshot",
    "unexpected_state",
    "unexpected_change",
    "unknown_pending",
))

_BUSY_RETRIES = 80
_BUSY_SLEEP_START = 0.005
_BUSY_SLEEP_MAX = 0.05


class ScopeChanged(RuntimeError):
    """The configured GitLab scope changed while a tick held a bound scope."""


class PauseResetRefused(ValueError):
    """A scoped tracked row is not eligible for explicit manual unpause."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class _Event(dict):
    """History event dict with read-only aliases for the epoch field."""

    def __missing__(self, key: str) -> Any:
        if key in ("ts", "time", "now", "timestamp", "created_at"):
            return self["at"]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self and key != "at":
            return super().get(key, default)
        if key not in self and key in ("ts", "time", "now", "timestamp", "created_at"):
            return self.get("at", default)
        return super().get(key, default)


def scope_for_config(config: dict[str, Any]) -> str:
    host = config.get("host")
    project = config.get("project")
    host = host if isinstance(host, str) else ("" if host is None else str(host))
    project = project if isinstance(project, str) else ("" if project is None else str(project))
    try:
        user_id = int(config.get("user_id") or 0)
    except (TypeError, ValueError):
        user_id = 0
    return json.dumps([host, project, user_id], ensure_ascii=False, separators=(",", ":"))


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class Store:
    """Per-user SQLite storage for tracked merge requests and automation state."""
    _pguard = True

    def __init__(self, path: str | os.PathLike[str]) -> None:
        raw = os.fspath(path)
        self._memory = raw == ":memory:" or raw.startswith("file:")
        self.path = Path(raw)
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if self._memory:
            self._memory_conn = sqlite3.connect(raw, timeout=30.0, isolation_level=None, check_same_thread=False, uri=raw.startswith("file:"))
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(os.fspath(self.path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            with self._lock:
                yield self._memory_conn
            return
        conn = self._new_conn()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        def schema(conn: sqlite3.Connection) -> None:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS auto_config ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS auto_rows ("
                "scope TEXT NOT NULL, url TEXT NOT NULL, data TEXT NOT NULL, "
                "PRIMARY KEY (scope, url))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS auto_history ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, "
                "url TEXT NOT NULL, kind TEXT NOT NULL, at NUMERIC NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_auto_history_scope_url "
                "ON auto_history(scope, url)"
            )

        with self._connection() as conn:
            if not self._memory:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    pass
            self._write_with(conn, lambda c: schema(c))

    def _write_with(self, conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        delay = _BUSY_SLEEP_START
        for attempt in range(_BUSY_RETRIES):
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    result = fn(conn)
                    conn.execute("COMMIT")
                    return result
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or attempt == _BUSY_RETRIES - 1:
                    raise
                time.sleep(delay)
                delay = min(_BUSY_SLEEP_MAX, delay * 1.5)
        raise RuntimeError("unreachable")

    @contextmanager
    def _transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connection() as conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            else:
                yield conn

    def _run_write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        delay = _BUSY_SLEEP_START
        for attempt in range(_BUSY_RETRIES):
            try:
                with self._transaction(write=True) as conn:
                    return fn(conn)
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or attempt == _BUSY_RETRIES - 1:
                    raise
                time.sleep(delay)
                delay = min(_BUSY_SLEEP_MAX, delay * 1.5)
        raise RuntimeError("unreachable")

    # -- configuration -------------------------------------------------
    def _config_row(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT data FROM auto_config WHERE id = 1").fetchone()
        stored: dict[str, Any] = {}
        if row is not None:
            try:
                parsed = json.loads(row[0])
                if isinstance(parsed, dict):
                    stored = parsed
            except (TypeError, ValueError):
                stored = {}
        result = dict(CONFIG_DEFAULTS)
        result.update(stored)
        return result

    def _scope_key(self, conn: sqlite3.Connection) -> str:
        return scope_for_config(self._config_row(conn))

    def _scoped(self, conn: sqlite3.Connection, expected: str | None, expected_profile: str | None = None) -> str:
        current_cfg = self._config_row(conn)
        current = scope_for_config(current_cfg)
        if expected is not None and current != expected:
            raise ScopeChanged("Auto-merge configuration scope changed during tick")
        if expected_profile is not None:
            from .auto_feedback import profile_fingerprint
            if profile_fingerprint(current_cfg) != expected_profile:
                raise ScopeChanged("Auto-merge configuration profile changed during tick")
        return current

    def scope(self) -> str:
        with self._connection() as conn:
            return self._scope_key(conn)

    def config(self) -> dict[str, Any]:
        with self._connection() as conn:
            return self._config_row(conn)

    def configure(
        self,
        *,
        expected_scope: str | None = None,
        expected_profile: str | None = None,
        **updates: Any,
    ) -> dict[str, Any]:
        def apply(conn: sqlite3.Connection) -> dict[str, Any]:
            self._scoped(conn, expected_scope, expected_profile)
            current = self._config_row(conn)
            for key, value in updates.items():
                if key in ("enabled", "observe_only", "resolve_discussions"):
                    current[key] = bool(value)
                elif key == "user_id":
                    if value is None:
                        current[key] = 0
                    else:
                        current[key] = int(value)
                elif key in ("host", "project", "target_branch"):
                    current[key] = "" if value is None else str(value)
                else:
                    current[key] = value
            conn.execute(
                "INSERT INTO auto_config(id, data) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (json.dumps(current, ensure_ascii=False, sort_keys=True),),
            )
            return current

        return self._run_write(apply)

    # -- tracked rows --------------------------------------------------
    @staticmethod
    def _decode_row(url: str, raw: str | None) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
            except (TypeError, ValueError):
                data = {}
        result: dict[str, Any] = {"url": url}
        for key, value in data.items():
            if key != "url":
                result[key] = value
        for key, value in ROW_DEFAULTS.items():
            result.setdefault(key, value)
        return result

    @staticmethod
    def _encode_row(data: dict[str, Any]) -> str:
        clean = {k: v for k, v in data.items() if k != "url"}
        return json.dumps(clean, ensure_ascii=False, sort_keys=True)

    def get(self, url: str, *, scope: str | None = None, expected_profile: str | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                current_scope = self._scoped(conn, scope, expected_profile)
                row = conn.execute(
                    "SELECT data FROM auto_rows WHERE scope = ? AND url = ?", (current_scope, url)
                ).fetchone()
            finally:
                conn.execute("COMMIT")
        if row is None:
            return {}
        return self._decode_row(url, row[0])

    def config_and_row(
        self, url: str, *, scope: str | None = None, expected_profile: str | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                cfg = self._config_row(conn)
                current_scope = self._scoped(conn, scope, expected_profile)
                row = conn.execute(
                    "SELECT data FROM auto_rows WHERE scope = ? AND url = ?", (current_scope, url)
                ).fetchone()
            finally:
                conn.execute("COMMIT")
        return cfg, ({} if row is None else self._decode_row(url, row[0]))

    def update(self, url: str, *, scope: str | None = None, expected_profile: str | None = None,
               require_enabled: bool = False, **fields: Any) -> dict[str, Any]:
        clean_fields = {k: v for k, v in fields.items() if k != "url"}

        def apply(conn: sqlite3.Connection) -> dict[str, Any]:
            current_scope = self._scoped(conn, scope, expected_profile)
            if require_enabled and self._config_row(conn).get("enabled") is not True:
                raise ScopeChanged("Auto-merge disabled before SHA refresh")
            row = conn.execute(
                "SELECT data FROM auto_rows WHERE scope = ? AND url = ?", (current_scope, url)
            ).fetchone()
            current = self._decode_row(url, row[0] if row is not None else None)
            for key, value in clean_fields.items():
                current[key] = value
            conn.execute(
                "INSERT INTO auto_rows(scope, url, data) VALUES (?, ?, ?) "
                "ON CONFLICT(scope, url) DO UPDATE SET data = excluded.data",
                (current_scope, url, self._encode_row(current)),
            )
            return current

        return self._run_write(apply)

    def clear_pending(self, url: str, *, scope: str) -> None:
        """Clear an unattempted pending marker in its original scope without touching other scopes."""
        def apply(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT data FROM auto_rows WHERE scope = ? AND url = ?", (scope, url)
            ).fetchone()
            if row is None:
                return
            current = self._decode_row(url, row[0])
            current["pending"] = None
            conn.execute(
                "UPDATE auto_rows SET data = ? WHERE scope = ? AND url = ?",
                (self._encode_row(current), scope, url),
            )

        self._run_write(apply)

    def reset_paused(
        self,
        url: str,
        now: float,
        *,
        scope: str | None = None,
        expected_profile: str | None = None,
        allowed_reasons: Any = UNPAUSE_REASONS,
    ) -> dict[str, Any]:
        """Atomically reset one scoped paused row and append its unpause audit event."""
        allowed = frozenset(allowed_reasons)

        def apply(conn: sqlite3.Connection) -> dict[str, Any]:
            current_scope = self._scoped(conn, scope, expected_profile)
            stored = conn.execute(
                "SELECT data FROM auto_rows WHERE scope = ? AND url = ?",
                (current_scope, url),
            ).fetchone()
            if stored is None:
                raise PauseResetRefused(
                    "mr_not_tracked",
                    "Tracked MR row does not exist for manual unpause",
                    details={"url": url},
                )
            current = self._decode_row(url, stored[0])
            status = current.get("status")
            reason = current.get("paused_reason")
            if status != "paused":
                raise PauseResetRefused(
                    "mr_not_paused",
                    "Tracked MR row is not paused",
                    details={"url": url, "status": status, "paused_reason": reason},
                )
            if reason not in allowed:
                raise PauseResetRefused(
                    "pause_reason_not_resettable",
                    f"Paused reason {reason!r} cannot be manually unpaused",
                    details={
                        "url": url,
                        "status": status,
                        "paused_reason": reason,
                        "allowed_reasons": sorted(allowed),
                    },
                )
            current.update({
                "status": "new",
                "paused_reason": None,
                "sha": None,
                "threads": None,
                "all_threads": None,
                "pending": None,
            })
            conn.execute(
                "UPDATE auto_rows SET data = ? WHERE scope = ? AND url = ?",
                (self._encode_row(current), current_scope, url),
            )
            self._append_history(conn, current_scope, url, "unpaused", now)
            return current

        return self._run_write(apply)

    unpause = reset_paused

    def rows(self, *, scope: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            current_scope = self._scoped(conn, scope)
            found = conn.execute(
                "SELECT url, data FROM auto_rows WHERE scope = ? ORDER BY url", (current_scope,)
            ).fetchall()
        return [self._decode_row(url, data) for url, data in found]

    def reconcile(self, urls: Any, now: float, *, scope: str | None = None, expected_profile: str | None = None) -> None:
        """Reconcile tracked rows against the complete list of own open MR URLs."""
        if urls is None or isinstance(urls, (str, bytes, bytearray, dict)):
            raise TypeError("reconcile URLs must be an iterable of strings")
        try:
            iterator = iter(urls)
        except TypeError as exc:
            raise TypeError("reconcile URLs must be an iterable of strings") from exc
        incoming: list[str] = []
        seen: set[str] = set()
        for url in iterator:
            if not isinstance(url, str) or not url:
                raise ValueError("reconcile URLs must be non-empty strings")
            if url not in seen:
                seen.add(url)
                incoming.append(url)

        def apply(conn: sqlite3.Connection) -> None:
            current_scope = self._scoped(conn, scope, expected_profile)
            existing = {
                url: self._decode_row(url, data)
                for url, data in conn.execute(
                    "SELECT url, data FROM auto_rows WHERE scope = ?", (current_scope,)
                ).fetchall()
            }
            for url in incoming:
                row = existing.get(url)
                if row is None:
                    row = {"url": url, **ROW_DEFAULTS}
                    conn.execute(
                        "INSERT INTO auto_rows(scope, url, data) VALUES (?, ?, ?)",
                        (current_scope, url, self._encode_row(row)),
                    )
                elif row.get("absent_since") is not None:
                    row["absent_since"] = None
                    conn.execute(
                        "UPDATE auto_rows SET data = ? WHERE scope = ? AND url = ?",
                        (self._encode_row(row), current_scope, url),
                    )
            for url, row in existing.items():
                if url in seen:
                    continue
                absent_since = row.get("absent_since")
                if absent_since is None:
                    row["absent_since"] = now
                    conn.execute(
                        "UPDATE auto_rows SET data = ? WHERE scope = ? AND url = ?",
                        (self._encode_row(row), current_scope, url),
                    )
                    continue
                pending = row.get("pending")
                if isinstance(pending, str):
                    if pending.strip() == "merge":
                        pending = {"action": "merge"}
                    else:
                        try:
                            pending = json.loads(pending)
                        except ValueError:
                            pending = None
                if pending == "merge" or (isinstance(pending, dict) and pending.get("action") == "merge"):
                    # Pending merge must be recovered by readback before
                    # absence retention can delete the row and its history.
                    continue
                try:
                    absent_for = float(now) - float(absent_since)
                except (TypeError, ValueError):
                    continue
                if absent_for >= ABSENT_TTL_SECONDS:
                    conn.execute(
                        "DELETE FROM auto_history WHERE scope = ? AND url = ?", (current_scope, url)
                    )
                    conn.execute(
                        "DELETE FROM auto_rows WHERE scope = ? AND url = ?", (current_scope, url)
                    )

        return self._run_write(apply)

    # -- history -------------------------------------------------------
    @staticmethod
    def _append_history(conn: sqlite3.Connection, scope: str, url: str, kind: str, now: float) -> None:
        conn.execute(
            "INSERT INTO auto_history(scope, url, kind, at) VALUES (?, ?, ?, ?)",
            (scope, url, str(kind), now),
        )
        conn.execute(
            "DELETE FROM auto_history WHERE scope = ? AND url = ? AND id NOT IN ("
            "SELECT id FROM auto_history WHERE scope = ? AND url = ? "
            "ORDER BY id DESC LIMIT ?)",
            (scope, url, scope, url, HISTORY_PER_URL_MAX),
        )
        conn.execute(
            "DELETE FROM auto_history WHERE scope = ? AND id NOT IN ("
            "SELECT id FROM auto_history WHERE scope = ? ORDER BY id DESC LIMIT ?)",
            (scope, scope, HISTORY_TOTAL_MAX),
        )

    def event(self, url: str, kind: str, now: float, *, scope: str | None = None, expected_profile: str | None = None) -> dict[str, Any]:
        def apply(conn: sqlite3.Connection) -> None:
            current_scope = self._scoped(conn, scope, expected_profile)
            self._append_history(conn, current_scope, url, str(kind), now)

        self._run_write(apply)
        return _Event(url=url, kind=str(kind), at=now)

    def history(self, limit: int = 50, *, scope: str | None = None) -> list[dict[str, Any]]:
        try:
            bounded = int(limit)
        except (TypeError, ValueError):
            bounded = 50
        if bounded <= 0:
            return []
        with self._connection() as conn:
            current_scope = self._scoped(conn, scope)
            found = conn.execute(
                "SELECT url, kind, at FROM auto_history WHERE scope = ? "
                "ORDER BY id DESC LIMIT ?",
                (current_scope, bounded),
            ).fetchall()
        return [_Event(url=url, kind=kind, at=at) for url, kind, at in found]
