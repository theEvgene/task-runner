"""Compact, bounded, diagnostic-only operation timing journal (schema operation-timings/1).

The journal stores only metadata: operation/attempt identifiers, a shared launch
run id, action type, stage, host, start time, duration, outcome and an opaque
safe resource key. Request/response bodies, corporate content and secrets are
never accepted: sanitization is allowlist-first and drops unknown keys.

Collection is best-effort and never changes an operation result. The summary is
read-only and separates measured intervals from hypotheses. Nested or
parallel intervals are unioned per stage so they are never counted twice.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "operation-timings/1"
EVENT_SCHEMA = "operation-timings-event/1"
SUMMARY_SCHEMA = "operation-timings-summary/1"

MAX_EVENTS = 5000
MAX_BYTES = 1_000_000
MAX_STRING = 160
DEFAULT_LONG_WAIT_MS = 30_000
CLOCK_SKEW_TOLERANCE_MS = 1000

STAGES = (
    "submission",
    "queue_wait",
    "lenovo_exec",
    "auth",
    "external_request",
    "retry",
    "result_return",
    "tool_call",
    "other",
)

_STAGE_ALIASES = {
    "submit": "submission",
    "bridge_submit": "submission",
    "call": "submission",
    "queue": "queue_wait",
    "queue_wait": "queue_wait",
    "lenovo": "lenovo_exec",
    "execution": "lenovo_exec",
    "lenovo_exec": "lenovo_exec",
    "auth": "auth",
    "authorization": "auth",
    "external": "external_request",
    "external_request": "external_request",
    "read": "external_request",
    "retry": "retry",
    "result": "result_return",
    "result_return": "result_return",
    "tool_call": "tool_call",
    "invocation": "tool_call",
    "other": "other",
}

_SECRET_RE = re.compile(
    r"(?i)(password|passwd|secret|token|cookie|authorization|bearer|api[_-]?key)\s*[:=]?\s*\S*"
)
_SECRET_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|cookie|authorization|api[_-]?key|body|payload|content|request|response)"
)
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_OUTCOMES = {"ok", "error", "timeout", "cancelled", "unknown"}
_HOSTS = {"dell", "lenovo", "local", "unknown"}


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _parse_time(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if number >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if text.replace(".", "", 1).isdigit():
                return float(text)
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            return None
    return None


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")
    except (OSError, OverflowError, ValueError):
        return None


def _clean_text(value: Any, limit: int = MAX_STRING) -> str | None:
    if value is None:
        return None
    text = _CONTROL_RE.sub("", str(value)).strip()
    text = _SECRET_RE.sub("<redacted>", text)
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text or None


def _clean_ident(value: Any) -> str | None:
    text = _clean_text(value, MAX_STRING)
    if text is None:
        return None
    if _SAFE_KEY_RE.fullmatch(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
    return f"sha:{digest}"


def _clean_resource(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return _clean_ident(value)


def _stage(value: Any, action_type: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in _STAGE_ALIASES:
        return _STAGE_ALIASES[raw]
    if raw in STAGES:
        return raw
    action = (action_type or "").lower()
    for prefix, stage in (
        ("queue", "queue_wait"),
        ("lenovo", "lenovo_exec"),
        ("auth", "auth"),
        ("external", "external_request"),
        ("read", "external_request"),
        ("retry", "retry"),
        ("result", "result_return"),
        ("submit", "submission"),
    ):
        if action.startswith(prefix) or f":{prefix}" in action:
            return stage
    return "other"


def default_journal_path() -> Path:
    explicit = os.environ.get("T_OPERATION_TIMINGS_FILE")
    if explicit:
        return Path(explicit).expanduser().absolute()
    return (Path.home() / ".config" / "task-runner" / "timings" / "events.jsonl").absolute()


def _disabled() -> bool:
    return os.environ.get("T_OPERATION_TIMINGS", "").strip().lower() in {"0", "off", "false", "no"}


def sanitize_event(event: dict[str, Any], *, now: float | None = None) -> dict[str, Any] | None:
    """Return a bounded metadata-only event or ``None`` for unusable input."""
    if not isinstance(event, dict):
        return None
    current = _now_iso() if now is None else _iso(now)
    op_id = _clean_ident(event.get("op_id"))
    attempt_id = _clean_ident(event.get("attempt_id")) or "1"
    run_id = _clean_ident(event.get("run_id") or op_id)
    action_type = _clean_text(event.get("action_type") or event.get("action"), 80) or "unknown"
    if not op_id and not run_id:
        return None
    started = _parse_time(event.get("started_at") if "started_at" in event else event.get("start"))
    duration = event.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        duration = None
    ended = _parse_time(event.get("ended_at"))
    if duration is None and ended is not None and started is not None:
        duration = max(0.0, (ended - started) * 1000.0)
    if ended is None and duration is not None and started is not None:
        ended = started + max(0.0, float(duration)) / 1000.0
    if duration is not None and duration < 0:
        duration = None
        ended = None
    outcome = str(event.get("outcome") or event.get("status") or "unknown").strip().lower()
    if outcome in {"success", "completed"}:
        outcome = "ok"
    if outcome not in _OUTCOMES:
        outcome = "unknown"
    host = str(event.get("host") or "unknown").strip().lower()
    if host not in _HOSTS:
        host = "unknown"
    skew = event.get("clock_skew_ms")
    if isinstance(skew, bool) or not isinstance(skew, (int, float)):
        skew = None
    recovered_from = _clean_ident(event.get("recovered_from") or event.get("resolved_from_unknown"))
    recovered = bool(event.get("recovered")) or bool(recovered_from) or bool(
        event.get("resumed") or event.get("cached") or event.get("reconciled")
    )
    if recovered and not recovered_from and event.get("source_op_id"):
        recovered_from = _clean_ident(event.get("source_op_id"))
    return {
        "schema": EVENT_SCHEMA,
        "recorded_at": current,
        "run_id": run_id,
        "op_id": op_id,
        "attempt_id": attempt_id,
        "action_type": action_type,
        "stage": _stage(event.get("stage"), action_type),
        "tool": _clean_ident(event.get("tool")) or "unknown",
        "host": host,
        "started_at": _iso(started),
        "ended_at": _iso(ended),
        "duration_ms": None if duration is None else round(float(duration), 3),
        "outcome": outcome,
        "job_id": _clean_ident(event.get("job_id")),
        "resource_key": _clean_resource(event.get("resource_key")),
        "recovered_from": recovered_from,
        "recovered": recovered,
        "clock_skew_ms": None if skew is None else round(float(skew), 3),
    }


def _trim_lines(lines: list[str], new_line: str) -> list[str]:
    cap = MAX_BYTES - len(new_line.encode("utf-8"))
    kept: list[str] = []
    total = 0
    for line in reversed(lines[-(MAX_EVENTS - 1):]):
        size = len(line.encode("utf-8"))
        if total + size > max(0, cap):
            break
        kept.append(line)
        total += size
    kept.reverse()
    kept.append(new_line.rstrip("\n"))
    return kept


def _acquire_lock(target: Path, timeout: float = 15.0) -> Path | None:
    lock = target.with_name(target.name + ".lock")
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.mkdir(lock)
            return lock
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30.0:
                    os.rmdir(lock)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)
        except OSError:
            return None


def _release_lock(lock: Path | None) -> None:
    if lock is None:
        return
    try:
        os.rmdir(lock)
    except OSError:
        pass


def append_event(event: dict[str, Any], *, path: str | Path | None = None) -> Path | None:
    """Append one sanitized event with cross-runtime locked bounded retention."""
    if _disabled():
        return None
    clean = sanitize_event(event)
    if clean is None:
        return None
    target = Path(path).expanduser().absolute() if path else default_journal_path()
    line = json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n"
    lock: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock = _acquire_lock(target)
        if lock is None:
            return None
        existing: list[str] = []
        if target.is_file():
            try:
                existing = target.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                existing = []
        kept = _trim_lines([item for item in existing if item.strip()], line)
        temp = target.with_name(target.name + f".{os.getpid()}.tmp")
        temp.write_text("".join(item + "\n" for item in kept), encoding="utf-8")
        os.replace(temp, target)
        return target
    except (OSError, ValueError):
        return None
    finally:
        _release_lock(lock)


def read_events(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Read valid sanitized events from a bounded journal; never raise."""
    target = Path(path).expanduser().absolute() if path else default_journal_path()
    try:
        if not target.is_file():
            return []
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    events: list[dict[str, Any]] = []
    for line in raw.splitlines()[-MAX_EVENTS:]:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        cleaned = sanitize_event(item)
        if cleaned is not None:
            events.append(cleaned)
    return events


def record_event(
    *,
    op_id: str | None = None,
    action_type: str,
    stage: str | None = None,
    run_id: str | None = None,
    attempt_id: str | None = "1",
    tool: str = "unknown",
    host: str | None = None,
    started_at: Any = None,
    duration_ms: float | None = None,
    ended_at: Any = None,
    outcome: str = "ok",
    job_id: str | None = None,
    resource_key: str | None = None,
    recovered_from: str | None = None,
    recovered: bool = False,
    clock_skew_ms: float | None = None,
    path: str | Path | None = None,
) -> Path | None:
    """Record one timing event. Returns the journal path or ``None``."""
    if not op_id:
        argv = sys.argv or []
        if "--op-id" in argv:
            idx = argv.index("--op-id")
            if idx + 1 < len(argv):
                op_id = argv[idx + 1]
    resolved_run = run_id or os.environ.get("T_OPERATION_RUN_ID") or op_id
    resolved_attempt = attempt_id or os.environ.get("T_OPERATION_ATTEMPT_ID") or "1"
    resolved_host = host or os.environ.get("T_OPERATION_HOST") or "dell"
    if started_at is None:
        started_at = _now_iso()
    return append_event(
        {
            "op_id": op_id or resolved_run,
            "attempt_id": resolved_attempt,
            "run_id": resolved_run,
            "action_type": action_type,
            "stage": stage,
            "tool": tool,
            "host": resolved_host,
            "started_at": started_at,
            "duration_ms": duration_ms,
            "ended_at": ended_at,
            "outcome": outcome,
            "job_id": job_id,
            "resource_key": resource_key,
            "recovered_from": recovered_from,
            "recovered": recovered,
            "clock_skew_ms": clock_skew_ms,
        },
        path=path,
    )


def record_from_log(tool: str, record: dict[str, Any], *, path: str | Path | None = None) -> Path | None:
    """Translate an existing CLI invocation log record into one tool_call timing event."""
    try:
        if not isinstance(record, dict):
            return None
        duration = record.get("duration_ms")
        end = _parse_time(record.get("ts")) or _parse_time(_now_iso())
        start = None if end is None or not isinstance(duration, (int, float)) else max(0.0, end - duration / 1000.0)
        command = _clean_text(record.get("command"), 64) or "cli"
        status = str(record.get("status") or "").lower()
        error_code = str(record.get("error_code") or "").lower()
        outcome = "ok" if status in {"ok", "success"} else ("timeout" if "timeout" in error_code else "error")
        mode = str(record.get("mode") or record.get("intent") or "").lower()
        host = "lenovo" if mode in {"lenovo-local", "local"} else "dell"
        target = record.get("target")
        resource = target if isinstance(target, str) and target else None
        recovered_from = record.get("recovered_from") or record.get("resolved_from_unknown")
        recovered = bool(
            record.get("recovered")
            or recovered_from
            or record.get("resumed")
            or record.get("cached")
            or record.get("reconciled")
        )
        return record_event(
            op_id=record.get("op_id"),
            action_type=f"{tool}:{command}",
            stage="tool_call",
            run_id=record.get("run_id"),
            attempt_id=record.get("attempt_id") or "1",
            tool=tool,
            host=record.get("host") or host,
            started_at=_iso(start) or record.get("ts"),
            duration_ms=duration if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
            outcome=outcome,
            job_id=record.get("job_id"),
            resource_key=resource,
            recovered=recovered,
            recovered_from=recovered_from,
            path=path,
        )
    except Exception:
        return None


def summarize(*args, **kwargs):
    from operation_timings_summary import summarize as _impl
    return _impl(*args, **kwargs)


def main(argv: list[str] | None = None) -> int:
    from operation_timings_cli import main as _impl
    return _impl(argv)
