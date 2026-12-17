"""Pure snapshot/row helpers for the Lenovo auto-merge engine."""
from __future__ import annotations

import json

_BAD = object()


class _Pause(Exception):
    def __init__(self, reason):
        self.reason = reason


def _mr_lock(url, manual=False):
    from . import auto_lock
    return auto_lock.mr_lock(url, manual=manual)


def _threads(value):
    if not isinstance(value, dict):
        return None
    try:
        return {str(k): str(v) for k, v in value.items()}
    except Exception:
        return None


def _raw(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _stored_threads(row):
    value = row.get("threads")
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return _BAD
    out = _threads(value)
    return out if out is not None else _BAD


def _stored_pending(row):
    value = row.get("pending")
    if value is None or value is False or value == "":
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return {"action": value}
    if isinstance(value, dict):
        return dict(value)
    return {"action": str(value)}


def _merge_pending(pending):
    return isinstance(pending, dict) and pending.get("action") == "merge"


def _valid_snap(snap):
    s, t = snap.get("sha"), snap.get("target_branch")
    return bool(isinstance(s, str) and s and isinstance(t, str) and t and _threads(snap.get("threads")) is not None)


def _skip_absent(row, pending):
    return row.get("absent_since") is not None and not _merge_pending(pending)
