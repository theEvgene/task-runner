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


def _interval(event: dict[str, Any]) -> tuple[float, float] | None:
    start = _parse_time(event.get("started_at"))
    duration = event.get("duration_ms")
    if start is None or isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        return None
    return start, start + float(duration) / 1000.0


def _union_ms(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return round(max(0.0, total) * 1000.0, 3)


def _is_recovered(event: dict[str, Any]) -> bool:
    return bool(
        event.get("recovered")
        or event.get("recovered_from")
        or event.get("resolved_from_unknown")
        or event.get("resumed")
        or event.get("cached")
        or event.get("reconciled")
    )


def _filter_events(
    events: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    op_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]]:
    selected = []
    for event in events:
        if run_id and event.get("run_id") != run_id:
            continue
        if op_id and event.get("op_id") != op_id:
            continue
        if job_id and event.get("job_id") != job_id:
            continue
        selected.append(event)
    return selected


def summarize(
    events: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    op_id: str | None = None,
    job_id: str | None = None,
    long_wait_ms: float = DEFAULT_LONG_WAIT_MS,
) -> dict[str, Any]:
    """Build a machine-readable summary; measured causes stay separate from hypotheses."""
    selected = _filter_events(events, run_id=run_id, op_id=op_id, job_id=job_id)
    stage_intervals: dict[str, list[tuple[float, float]]] = {stage: [] for stage in STAGES}
    unknown_intervals: list[dict[str, Any]] = []
    all_intervals: list[tuple[float, float]] = []
    for event in selected:
        interval = _interval(event)
        if interval is None:
            unknown_intervals.append(
                {
                    "op_id": event.get("op_id"),
                    "attempt_id": event.get("attempt_id"),
                    "action_type": event.get("action_type"),
                    "stage": event.get("stage"),
                    "reason": "missing_or_invalid_start_or_duration",
                }
            )
            continue
        stage = event.get("stage") if event.get("stage") in stage_intervals else "other"
        stage_intervals[stage].append(interval)
        all_intervals.append(interval)

    stages: dict[str, Any] = {}
    for stage in STAGES:
        items = stage_intervals[stage]
        unknown_count = sum(1 for item in unknown_intervals if item["stage"] == stage)
        if items or unknown_count:
            stages[stage] = {
                "measured_ms": _union_ms(items),
                "event_count": len(items) + unknown_count,
                "unknown_count": unknown_count,
            }
        else:
            stages[stage] = {"measured_ms": 0.0, "event_count": 0, "unknown_count": 0}

    submissions = [
        event for event in selected
        if event.get("stage") == "submission" and not _is_recovered(event)
    ]
    recovered = [event for event in selected if _is_recovered(event)]
    retries = [event for event in selected if event.get("stage") == "retry"]
    job_ids = sorted({str(event["job_id"]) for event in selected if event.get("job_id")})
    # Deduplicate resumed/cached/reconciled/resolved-from-unknown work on the
    # original job id: one original job is never counted as a new submission.
    submission_keys = {
        str(event.get("job_id") or event.get("op_id") or event.get("run_id"))
        for event in submissions
    }
    calls = len(submission_keys)

    elapsed_ms = None
    coverage_ms = None
    gaps_ms = None
    if all_intervals:
        span_start = min(item[0] for item in all_intervals)
        span_end = max(item[1] for item in all_intervals)
        elapsed_ms = round(max(0.0, (span_end - span_start) * 1000.0), 3)
        coverage_ms = _union_ms(all_intervals)
        gaps_ms = round(max(0.0, elapsed_ms - coverage_ms), 3)

    # Clock skew: explicit measurements plus an inferred contradiction where a
    # Dell result-return interval starts before a Lenovo execution ends for one job.
    skew_values: list[dict[str, Any]] = []
    for event in selected:
        value = event.get("clock_skew_ms")
        if isinstance(value, (int, float)) and abs(value) > CLOCK_SKEW_TOLERANCE_MS:
            skew_values.append(
                {
                    "kind": "explicit",
                    "host": event.get("host"),
                    "job_id": event.get("job_id"),
                    "skew_ms": round(float(value), 3),
                }
            )
    job_groups: dict[str, list[dict[str, Any]]] = {}
    for event in selected:
        if event.get("job_id"):
            job_groups.setdefault(str(event["job_id"]), []).append(event)
    for job, group in job_groups.items():
        results = [e for e in group if e.get("stage") == "result_return"]
        executions = [e for e in group if e.get("stage") == "lenovo_exec"]
        for result in results:
            r_iv = _interval(result)
            for execution in executions:
                e_iv = _interval(execution)
                if r_iv and e_iv and r_iv[0] < e_iv[1] - CLOCK_SKEW_TOLERANCE_MS / 1000.0:
                    skew_values.append(
                        {
                            "kind": "inferred_from_overlap",
                            "host": execution.get("host"),
                            "job_id": job,
                            "skew_ms": round((e_iv[1] - r_iv[0]) * 1000.0, 3),
                        }
                    )
    hosts = sorted({str(event.get("host")) for event in selected if event.get("host") not in (None, "unknown")})
    if skew_values:
        skew_status = "detected"
        skew_measured = True
        skew_note = "Measured/inferred host clock discrepancy; cross-host wall-clock spans are unreliable."
    elif len(hosts) > 1:
        skew_status = "unknown"
        skew_measured = False
        skew_note = "Multiple hosts observed without a measured clock offset; cross-host wall-clock comparison is unknown. Same-clock duration_ms values are used where possible."
    else:
        skew_status = "not_measured_single_host"
        skew_measured = False
        skew_note = "No measured clock offset; durations are same-clock event duration_ms values."
    clock_skew = {
        "status": skew_status,
        "measured": skew_measured,
        "detected": bool(skew_values),
        "hosts": hosts,
        "tolerance_ms": CLOCK_SKEW_TOLERANCE_MS,
        "samples": skew_values,
        "note": skew_note,
    }

    measured_reasons: list[dict[str, Any]] = []
    external = [e for e in selected if e.get("stage") == "external_request"]
    read_groups: dict[str, list[dict[str, Any]]] = {}
    for event in external:
        action = str(event.get("action_type") or "").lower()
        if any(word in action for word in ("read", "get", "list", "fetch", "search", "view", "query")):
            key = event.get("resource_key") or event.get("action_type") or "unknown"
            read_groups.setdefault(str(key), []).append(event)
    repeated_reads = [
        {"resource_key": key, "count": len(group)}
        for key, group in sorted(read_groups.items())
        if len(group) > 1
    ]
    if repeated_reads:
        measured_reasons.append({"kind": "repeated_read", "details": repeated_reads})

    auth_events = [e for e in selected if e.get("stage") == "auth"]
    if len(auth_events) > 1:
        measured_reasons.append(
            {
                "kind": "repeated_authorization",
                "count": len(auth_events),
                "resources": sorted({str(e.get("resource_key") or "default") for e in auth_events}),
            }
        )

    long_waits = []
    for event in selected:
        if event.get("stage") != "queue_wait":
            continue
        duration = event.get("duration_ms")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= long_wait_ms:
            long_waits.append(
                {
                    "op_id": event.get("op_id"),
                    "job_id": event.get("job_id"),
                    "duration_ms": duration,
                }
            )
    if long_waits:
        measured_reasons.append({"kind": "long_wait", "threshold_ms": long_wait_ms, "details": long_waits})

    hypotheses: list[dict[str, Any]] = []
    for item in repeated_reads:
        hypotheses.append(
            {
                "kind": "caching_candidate",
                "hypothesis": True,
                "resource_key": item["resource_key"],
                "basis": f"{item['count']} measured reads of the same resource key",
            }
        )
    # Sequential non-overlapping external requests in one operation are a
    # candidate for parallel execution, never a measured cause.
    by_op: dict[str, list[tuple[float, float, dict[str, Any]]]] = {}
    for event in external:
        interval = _interval(event)
        if interval is not None:
            by_op.setdefault(str(event.get("op_id") or ""), []).append((interval[0], interval[1], event))
    for op_key, items in sorted(by_op.items()):
        ordered = sorted(items, key=lambda item: item[0])
        sequential = []
        for first, second in zip(ordered, ordered[1:]):
            if second[0] >= first[1] - 0.001 and first[2].get("resource_key") != second[2].get("resource_key"):
                sequential.append(
                    {
                        "first": first[2].get("resource_key") or first[2].get("action_type"),
                        "second": second[2].get("resource_key") or second[2].get("action_type"),
                        "serial_ms": round((second[1] - first[0]) * 1000.0, 3),
                    }
                )
        if sequential:
            hypotheses.append(
                {
                    "kind": "parallelizable_sequence",
                    "hypothesis": True,
                    "op_id": op_key or None,
                    "pairs": sequential,
                    "basis": "sequential non-overlapping external requests with distinct resource keys",
                }
            )

    return {
        "schema": SUMMARY_SCHEMA,
        "filters": {"run_id": run_id, "op_id": op_id, "job_id": job_id},
        "event_count": len(selected),
        "incomplete": bool(unknown_intervals) or not selected,
        "run_ids": sorted({str(e["run_id"]) for e in selected if e.get("run_id")}),
        "op_ids": sorted({str(e["op_id"]) for e in selected if e.get("op_id")}),
        "job_ids": job_ids,
        "attempt_ids": sorted({str(e["attempt_id"]) for e in selected if e.get("attempt_id")}),
        "calls": calls,
        "recoveries": len(recovered),
        "recovery_is_not_new_submission": True,
        "retries": len(retries),
        "elapsed_ms": elapsed_ms,
        "covered_ms": coverage_ms,
        "uncovered_gap_ms": gaps_ms,
        "stages": stages,
        "unknown_intervals": unknown_intervals,
        "clock_skew": clock_skew,
        "measured_reasons": measured_reasons,
        "hypotheses": hypotheses,
        "events": selected,
    }


def _load_and_summarize(args: argparse.Namespace) -> dict[str, Any]:
    events = read_events(args.journal)
    summary = summarize(
        events,
        run_id=args.run_id,
        op_id=args.op_id,
        job_id=args.job_id,
        long_wait_ms=getattr(args, "long_wait_ms", DEFAULT_LONG_WAIT_MS),
    )
    summary["journal"] = str(Path(args.journal).expanduser().absolute() if args.journal else default_journal_path())
    return summary


_HELP_COMMANDS = {
    "runs": {
        "description": "List run ids present in the timing journal.",
        "usage": "t-timings runs [--journal PATH] [--json]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
    "summary": {
        "description": "Summarize measured stage intervals, unknown intervals, recoveries and hypotheses.",
        "usage": "t-timings summary [--journal PATH] [--run-id ID] [--op-id ID] [--job-id ID] [--long-wait-ms MS]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--run-id": {"type": "string", "required": False, "description": "Filter by shared launch run id."},
            "--op-id": {"type": "string", "required": False, "description": "Filter by operation id."},
            "--job-id": {"type": "string", "required": False, "description": "Filter by signed job id."},
            "--long-wait-ms": {"type": "number", "required": False, "default": DEFAULT_LONG_WAIT_MS, "description": "Long-wait threshold."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
    "events": {
        "description": "List sanitized timing events matching optional filters.",
        "usage": "t-timings events [--journal PATH] [--run-id ID] [--op-id ID] [--job-id ID]",
        "options": {
            "--journal": {"type": "string", "required": False, "description": "Journal path override."},
            "--run-id": {"type": "string", "required": False, "description": "Filter by shared launch run id."},
            "--op-id": {"type": "string", "required": False, "description": "Filter by operation id."},
            "--job-id": {"type": "string", "required": False, "description": "Filter by signed job id."},
            "--json": {"type": "flag", "required": False, "description": "Machine-readable JSON help/output (default output is JSON)."},
        },
    },
}


def _help_payload(command: str | None = None) -> dict[str, Any]:
    commands = ({command: _HELP_COMMANDS[command]} if command in _HELP_COMMANDS
                else dict(_HELP_COMMANDS))
    return {
        "schema": SCHEMA,
        "ok": True,
        "name": "t-timings",
        "summary": "Read-only, non-interactive timing summary for operations.",
        "usage": ("t-timings <command> [options]" if not command
                  else _HELP_COMMANDS[command]["usage"]),
        "instructions": [
            "Read-only: this CLI never mutates the timing journal or re-runs an operation.",
            "Passive discovery is offline: `--help --json` needs no credentials, host access or network.",
            "Use `runs` first to find a run id, then `summary --run-id <ID>` for measured causes.",
            "`clock_skew.status` and `unknown_intervals` are explicit; unknown intervals are gaps, not zero.",
            "Recovered/cached/reconciled work on the original job is not counted as a new submission.",
            "Output is machine-readable JSON; invalid arguments return JSON with exit code 2.",
        ],
        "commands": commands,
        "workflows": [
            {
                "name": "discover-and-summarize",
                "steps": [
                    "python scripts/t-timings.py --help --json",
                    "python scripts/t-timings.py runs --json",
                    "python scripts/t-timings.py summary --run-id <RUN_ID> --json",
                    "python scripts/t-timings.py events --run-id <RUN_ID> --json",
                ],
                "verification": "summary.ok is true and clock_skew/unknown_intervals are inspected explicitly",
            }
        ],
        "exit_codes": {
            "0": "Success (read-only summary, events, runs or help).",
            "2": "Invalid arguments (stable JSON error; no journal mutation).",
        },
        "permissions": {
            "interactive": False,
            "mutates": False,
            "network": False,
        },
    }


def _format_human_help(payload: dict[str, Any]) -> str:
    lines = [payload["usage"], "", payload["summary"], "", "Instructions:"]
    for item in payload["instructions"]:
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("Commands:")
    for name, spec in payload["commands"].items():
        lines.append(f"  {name}: {spec['description']}")
        lines.append(f"    usage: {spec['usage']}")
        for flag, opt in spec["options"].items():
            tags = [opt["type"]]
            if opt.get("required"):
                tags.append("required")
            if "default" in opt:
                tags.append(f"default:{opt['default']}")
            lines.append(f"    {flag} ({', '.join(tags)})  {opt['description']}")
    lines.append("")
    lines.append("Workflows:")
    for workflow in payload["workflows"]:
        lines.append(f"  {workflow['name']}:")
        for step in workflow["steps"]:
            lines.append(f"    - {step}")
    lines.append("")
    lines.append("Exit codes:")
    for code, text in payload["exit_codes"].items():
        lines.append(f"  {code}: {text}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="t-timings", description="Read-only operation timing summary")
    parser.add_argument("--journal", help="Timing journal path override")
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    sub = parser.add_subparsers(dest="command")
    for name in ("summary", "events"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--journal", dest="journal_sub", help="Timing journal path override")
        cmd.add_argument("--run-id")
        cmd.add_argument("--op-id")
        cmd.add_argument("--job-id")
        cmd.add_argument("--json", action="store_true", help="Machine-readable JSON output")
        if name == "summary":
            cmd.add_argument("--long-wait-ms", type=float, default=DEFAULT_LONG_WAIT_MS)
    runs = sub.add_parser("runs")
    runs.add_argument("--journal", dest="journal_sub", help="Timing journal path override")
    runs.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if any(item in ("-h", "--help") for item in raw_args):
        command = next((item for item in raw_args if item in _HELP_COMMANDS), None)
        payload = _help_payload(command)
        if "--json" in raw_args:
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        else:
            print(_format_human_help(payload))
        return 0
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_args)
    except ValueError as exc:
        print(json.dumps({"schema": SCHEMA, "ok": False, "error": {"code": "invalid_args", "message": str(exc)},
                          "help": "python scripts/t-timings.py --help --json"}))
        return 2
    if getattr(args, "journal_sub", None):
        args.journal = args.journal_sub
    if not args.command:
        args.command = "summary"
        args.run_id = args.op_id = args.job_id = None
        args.long_wait_ms = DEFAULT_LONG_WAIT_MS
    if args.command == "runs":
        events = read_events(args.journal)
        runs = sorted({str(e["run_id"]) for e in events if e.get("run_id")})
        print(json.dumps({"schema": SCHEMA, "ok": True, "runs": runs}, ensure_ascii=False))
        return 0
    summary = _load_and_summarize(args)
    if args.command == "events":
        payload = {"schema": SCHEMA, "ok": True, "filters": summary["filters"], "events": summary["events"]}
    else:
        payload = {**summary, "schema": SCHEMA, "ok": True, "summary_schema": SUMMARY_SCHEMA}
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
