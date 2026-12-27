"""Shared defaults, errors, and scope helpers for the auto-merge SQLite store."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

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


def list_prefix(conn: sqlite3.Connection, scope: str) -> tuple[list[tuple[str, str]], int]:
    """Probe one extra row so short lists need no separate count."""
    from .auto_feedback import MAX_LIST_ROWS

    rows = conn.execute(
        "SELECT url, data FROM auto_rows WHERE scope = ? ORDER BY url LIMIT ?",
        (scope, MAX_LIST_ROWS + 1),
    ).fetchall()
    if len(rows) <= MAX_LIST_ROWS:
        return rows, len(rows)
    total = conn.execute(
        "SELECT COUNT(*) FROM auto_rows WHERE scope = ?", (scope,)
    ).fetchone()[0]
    return rows[:MAX_LIST_ROWS], total
