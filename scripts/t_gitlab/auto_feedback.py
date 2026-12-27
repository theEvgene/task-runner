"""Bounded operator feedback for Lenovo auto-merge ticks and listings.

The scheduled tick prints JSON to a hidden console; operators inspect the
last outcome through ``status`` instead.  Only a compact, sanitized summary
is persisted in the global store config, tagged with an opaque profile
fingerprint so switching profiles cannot expose a stale outcome.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

FEEDBACK_KEY = "auto_last_tick"
FEEDBACK_SCHEMA = "t-gitlab-auto-feedback/1"
MAX_LIST_ROWS = 100
MAX_FEEDBACK_BYTES = 1024
_MAX_COUNT = 1_000_000_000
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_OUTCOMES = frozenset(("ok", "blocked", "error", "disabled"))
_COUNT_KEYS = (
    "observed",
    "waiting",
    "errors",
    "merged",
    "performed",
    "paused",
    "skipped",
    "stopped",
)
_ERROR_EVENTS = frozenset((
    "error",
    "uncertain",
    "inspect_error",
    "discovery_incomplete",
    "row_error",
    "pending_unknown",
))
_PROFILE_FIELDS = (
    "host",
    "project",
    "target_branch",
    "observe_only",
    "resolve_discussions",
    "user_id",
)


def profile_fingerprint(config: Any) -> str:
    """Return an opaque, bounded fingerprint for the active auto-merge profile."""
    source = config if isinstance(config, dict) else {}
    values: list[list[Any]] = []
    for key in _PROFILE_FIELDS:
        value = source.get(key)
        if isinstance(value, bool):
            normalized: Any = value
        else:
            normalized = "" if value is None else str(value)
        values.append([key, normalized])
    raw = json.dumps(values, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def public_config(raw: Any) -> dict[str, Any]:
    """Return the operator-visible config without internal feedback state."""
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if key != FEEDBACK_KEY}


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, _MAX_COUNT)


def _stamp(value: Any, fallback: Any = None) -> int:
    for candidate in (value, fallback):
        if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
            continue
        if isinstance(candidate, float) and not math.isfinite(candidate):
            continue
        if candidate >= 0:
            return int(candidate)
    return 0


def _token(value: Any) -> str | None:
    if isinstance(value, str) and _TOKEN_RE.fullmatch(value):
        return value
    return None


def summarize_tick(result: Any, config: Any, *, now: Any = None) -> dict[str, Any]:
    """Build a compact, bounded summary from one engine tick result."""
    cfg = config if isinstance(config, dict) else {}
    data = result if isinstance(result, dict) else None
    counts = {key: 0 for key in _COUNT_KEYS}
    events = data.get("events") if data is not None else None
    if isinstance(events, (list, tuple)):
        for event in events:
            if not isinstance(event, dict):
                continue
            kind = event.get("event")
            if kind == "observed":
                counts["observed"] += 1
            elif kind == "waiting":
                counts["waiting"] += 1
            elif kind in _ERROR_EVENTS:
                counts["errors"] += 1
            elif kind in ("merged", "performed", "paused", "skipped", "stopped"):
                counts[kind] += 1
    for key in counts:
        counts[key] = min(counts[key], _MAX_COUNT)

    if data is None:
        ok = False
        enabled = bool(cfg.get("enabled"))
        observe_only = bool(cfg.get("observe_only"))
    else:
        ok = data.get("ok") is not False
        raw_enabled = data.get("enabled")
        raw_observe = data.get("observe_only")
        enabled = raw_enabled if isinstance(raw_enabled, bool) else bool(cfg.get("enabled"))
        observe_only = raw_observe if isinstance(raw_observe, bool) else bool(cfg.get("observe_only"))
    blocked = _token(data.get("blocked")) if data is not None else None
    if data is None:
        outcome = "error"
    elif not ok:
        outcome = "blocked" if blocked else "error"
        counts["errors"] = max(counts["errors"], 1)
    elif not enabled:
        outcome = "disabled"
    else:
        outcome = "ok"
    discovered = _count(data.get("discovered")) if data is not None else 0
    return {
        "schema": FEEDBACK_SCHEMA,
        "profile": profile_fingerprint(cfg),
        "at": _stamp(now, data.get("now") if data is not None else None),
        "outcome": outcome,
        "ok": ok,
        "enabled": enabled,
        "observe_only": observe_only,
        "discovered": discovered,
        "blocked": blocked,
        **counts,
    }


def _bounded_feedback(raw: Any, config: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("schema") != FEEDBACK_SCHEMA:
        return None
    if raw.get("profile") != profile_fingerprint(config):
        return None
    outcome = raw.get("outcome")
    if outcome not in _OUTCOMES:
        return None
    blocked = _token(raw.get("blocked"))
    if blocked is None and raw.get("blocked") is not None:
        return None
    out: dict[str, Any] = {
        "schema": FEEDBACK_SCHEMA,
        "profile": raw["profile"],
        "at": _stamp(raw.get("at")),
        "outcome": outcome,
        "ok": raw.get("ok") is True,
        "enabled": raw.get("enabled") is True,
        "observe_only": raw.get("observe_only") is True,
        "discovered": _count(raw.get("discovered")),
    }
    for key in _COUNT_KEYS:
        out[key] = _count(raw.get(key))
    out["blocked"] = blocked
    encoded = json.dumps(out, ensure_ascii=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_FEEDBACK_BYTES:
        return None
    return out


def read_feedback(config: Any) -> dict[str, Any] | None:
    """Return the bounded last-tick summary for the current profile, if any."""
    if not isinstance(config, dict):
        return None
    return _bounded_feedback(config.get(FEEDBACK_KEY), config)


def _persist_feedback(
    store: Any, summary: dict[str, Any], expected_scope: str | None, expected_profile: str | None
) -> None:
    kwargs: dict[str, Any] = {FEEDBACK_KEY: summary}
    if expected_scope is not None:
        kwargs["expected_scope"] = expected_scope
    if expected_profile is not None:
        kwargs["expected_profile"] = expected_profile
    store.configure(**kwargs)


def record_tick(
    store: Any,
    result: Any,
    *,
    now: Any = None,
    expected_scope: str | None = None,
    expected_profile: str | None = None,
) -> dict[str, Any] | None:
    """Persist the compact last-tick summary; never fail the tick itself."""
    try:
        from .auto_store import scope_for_config
        raw = store.config()
        if expected_scope is not None and isinstance(raw, dict) and scope_for_config(raw) != expected_scope:
            return None
        if expected_profile is not None and isinstance(raw, dict) and profile_fingerprint(raw) != expected_profile:
            return None
        summary = summarize_tick(result, raw, now=now)
        _persist_feedback(store, summary, expected_scope, expected_profile)
        return summary
    except Exception:
        return None


def record_failure(
    store: Any,
    exc: BaseException,
    *,
    now: Any = None,
    expected_scope: str | None = None,
    expected_profile: str | None = None,
) -> dict[str, Any] | None:
    """Persist a compact failed-tick summary when the engine raises."""
    try:
        from .auto_store import scope_for_config
        raw = store.config()
        if expected_scope is not None and isinstance(raw, dict) and scope_for_config(raw) != expected_scope:
            return None
        if expected_profile is not None and isinstance(raw, dict) and profile_fingerprint(raw) != expected_profile:
            return None
        result = {"ok": False, "now": now, "events": [{"event": "error", "error": type(exc).__name__}]}
        summary = summarize_tick(result, raw, now=now)
        _persist_feedback(store, summary, expected_scope, expected_profile)
        return summary
    except Exception:
        return None


def reset_stale(store: Any) -> bool:
    """Clear stored feedback when the active profile no longer matches it."""
    try:
        raw = store.config()
        if not isinstance(raw, dict) or FEEDBACK_KEY not in raw:
            return False
        stored = raw.get(FEEDBACK_KEY)
        if stored is None:
            return False
        if _bounded_feedback(stored, raw) is not None:
            return False
        store.configure(**{FEEDBACK_KEY: None})
        return True
    except Exception:
        return False


def bound_rows(
    rows: Any, limit: int = MAX_LIST_ROWS, *, total: int | None = None
) -> tuple[list[Any], dict[str, Any]]:
    """Bound list output while preserving total count and omission signal."""
    values = list(rows) if rows is not None else []
    cap = limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else MAX_LIST_ROWS
    cap = min(cap, MAX_LIST_ROWS)
    shown = values[:cap]
    if total is None:
        total = len(values)
    omitted = total - len(shown)
    meta = {
        "count": total,
        "returned": len(shown),
        "omitted": omitted,
        "truncated": omitted > 0,
    }
    return shown, meta
