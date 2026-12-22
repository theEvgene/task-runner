"""Structured local JSONL event logging with secret redaction."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import LOG_SCHEMA_VERSION
from .models import redact_secrets


def default_log_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).absolute()
    env_path = os.environ.get("T_GITLAB_LOG_FILE")
    if env_path:
        return Path(env_path).absolute()
    return (Path.home() / ".config" / "task-runner" / "logs" / "t-gitlab.jsonl").absolute()


import re

_SENSITIVE_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|cookie|api[_-]?key|authorization|key_content)")


def _sanitize_value(value: Any, *, key_name: str | None = None) -> Any:
    if key_name and _SENSITIVE_KEY_RE.search(key_name) and isinstance(value, str) and value:
        return "<redacted>"
    if isinstance(value, str):
        redacted = redact_secrets(value)
        return redacted if len(redacted) <= 512 else redacted[:509] + "..."
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(v, key_name=key_name) for v in value]
    return value


def log_event(
    *,
    op_id: str | None,
    command: str,
    mode: str,
    status: str,
    exit_code: int,
    duration_ms: int,
    target: str | None = None,
    error_code: str | None = None,
    job_id: str | None = None,
    args: dict[str, Any] | list[str] | None = None,
    log_path: str | Path | None = None,
) -> Path | None:
    """Append one JSONL record; never leak secrets and never break caller on I/O error."""
    path = default_log_path(log_path)
    record = _sanitize_value(
        {
            "schema": LOG_SCHEMA_VERSION,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "op_id": op_id,
            "command": command,
            "mode": mode,
            "target": target,
            "job_id": job_id,
            "status": status,
            "exit_code": exit_code,
            "duration_ms": int(duration_ms),
            "error_code": error_code,
            "args": args if args is not None else {},
        }
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        try:
            from operation_timings import record_from_log
            record_from_log("t-gitlab", record)
        except Exception:
            pass
        return path
    except OSError:
        return None
