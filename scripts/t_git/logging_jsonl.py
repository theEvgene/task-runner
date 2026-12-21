"""Structured local JSONL logging with secret redaction (practice 12)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from t_gitlab.logging_jsonl import _sanitize_value

from . import LOG_SCHEMA_VERSION


def default_log_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).absolute()
    env_path = os.environ.get("T_GIT_LOG_FILE")
    if env_path:
        return Path(env_path).absolute()
    return (Path.home() / ".config" / "task-runner" / "logs" / "t-git.jsonl").absolute()


def log_event(
    *,
    op_id: str | None,
    command: str,
    intent: str,
    status: str,
    exit_code: int,
    duration_ms: int,
    target: str | None = None,
    error_code: str | None = None,
    job_id: str | None = None,
    args: dict[str, Any] | None = None,
    log_path: str | Path | None = None,
) -> Path | None:
    path = default_log_path(log_path)
    record = _sanitize_value(
        {
            "schema": LOG_SCHEMA_VERSION,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "op_id": op_id,
            "command": command,
            "intent": intent,
            "target": target,
            "job_id": job_id,
            "status": status,
            "exit_code": exit_code,
            "duration_ms": int(duration_ms),
            "error_code": error_code,
            "args": args or {},
        }
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        try:
            from operation_timings import record_from_log
            record_from_log("t-git", record)
        except Exception:
            pass
        return path
    except OSError:
        return None
