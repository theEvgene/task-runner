"""Structured local JSONL event logging with secret redaction."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import LOG_SCHEMA_VERSION
from .models import redact_secrets

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|cookie|api[_-]?key|authorization|key_content|key_bytes|hmac_key|raw_key|b64_key)"
)

_SENSITIVE_ARG_FLAGS = frozenset(
    {
        "--secret",
        "--token",
        "--password",
        "--passwd",
        "--api-key",
        "--authorization",
        "--access-token",
        "--hmac-key",
        "-secret",
        "-token",
        "-password",
        "-passwd",
        "-apikey",
    }
)


def default_log_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).absolute()
    env_path = os.environ.get("T_LAN_LOG_FILE")
    if env_path:
        return Path(env_path).absolute()
    return (Path.home() / ".config" / "task-runner" / "logs" / "t-lan.jsonl").absolute()


def _sanitize_value(value: Any, *, key_name: str | None = None) -> Any:
    if key_name and _SENSITIVE_KEY_RE.search(key_name) and value not in (None, ""):
        return "<redacted>"
    if isinstance(value, str):
        redacted = redact_secrets(value)
        return redacted if len(redacted) <= 512 else redacted[:509] + "..."
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(v, key_name=key_name) for v in value]
    return value


def redact_cli_argv(argv: list[str] | None) -> list[str]:
    """Record only known option names and command names, never opaque values."""
    allowed = {"run", "status", "wait", "validate", "workflows", "eval", "--plan", "--help", "--json", "--command", "--argv-json", "--command-file", "--target", "--op-id", "--job-id", "--config", "--state-dir", "--log-file", "--dialect", "--timeout", "--wait", "--poll", "--cwd", "--expected-cwd", "--max-output", "--return-file", "--claim", "--target-command", "--baseline", "--metrics-out"}
    return [token.split("=", 1)[0] for token in (argv or []) if token.split("=", 1)[0] in allowed]


_SAFE_ERROR_REASONS = {
    "config_file_not_found": "Configuration file not found",
    "required_queue_settings_missing": "Required queue settings missing",
    "working_directory_missing": "Lenovo working directory missing",
}


def log_event(
    *,
    op_id: str | None,
    command: str,
    target: str | None,
    status: str,
    exit_code: int,
    duration_ms: int,
    error_code: str | None = None,
    error_reason: str | None = None,
    job_id: str | None = None,
    args: dict[str, Any] | list[str] | None = None,
    log_path: str | Path | None = None,
) -> Path | None:
    """Append one redacted JSONL invocation record; never fail caller on I/O errors."""
    path = default_log_path(log_path)
    record = _sanitize_value(
        {
            "schema": LOG_SCHEMA_VERSION,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "op_id": op_id,
            "command": command,
            "target": target,
            "job_id": job_id,
            "status": status,
            "exit_code": int(exit_code),
            "duration_ms": int(duration_ms),
            "error_code": error_code,
            "error_reason": (
                _SAFE_ERROR_REASONS.get(error_reason, error_code.replace("_", " "))
                if error_code else None
            ),
            "args": {"argv": redact_cli_argv(args.get("argv", []))} if isinstance(args, dict) else {"argv": redact_cli_argv(args)},
        }
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return path
    except OSError:
        return None
