"""Pure snapshot/row helpers for the Lenovo auto-merge engine."""
from __future__ import annotations

import json

_BAD = object()


class _Pause(Exception):
    def __init__(self, reason):
        self.reason = reason


class _Skip(Exception):
    def __init__(self, reason):
        self.reason = reason


def _mr_lock(url, manual=False):
    from . import auto_lock
    return auto_lock.mr_lock(url, manual=manual)


def _manual_waiting(url):
    from . import auto_lock
    return auto_lock.manual_waiting(url)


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


_RECOVERABLE_PAUSES = ("sha_changed", "threads_changed", "target_drift")


def _paused_blocked(row, pending):
    status = row.get("status")
    if status == "merged":
        return True
    if status != "paused":
        return False
    return not (row.get("paused_reason") in _RECOVERABLE_PAUSES and pending is None)


def _snapshot_updates(row, snap, current, stored, all_cur, stored_all):
    """Tracked heads, thread snapshots, and legacy pauses need a settling tick."""
    old_sha = row.get("sha")
    sha_changed = isinstance(old_sha, str) and bool(old_sha) and old_sha != snap.get("sha")
    thread_changed = (stored is not None and stored != current) or (
        stored_all is not None and all_cur is not None and stored_all != all_cur)
    legacy = row.get("status") == "paused" and row.get("paused_reason") in _RECOVERABLE_PAUSES
    updates = {}
    if old_sha != snap.get("sha"):
        updates["sha"] = snap.get("sha")
    if stored is None or stored != current:
        updates["threads"] = _raw(current)
    if all_cur is not None and (stored_all is None or stored_all != all_cur):
        updates["all_threads"] = _raw(all_cur)
    if row.get("status") != "active":
        updates["status"] = "active"
    if legacy:
        updates["paused_reason"] = None
    return updates, sha_changed or thread_changed or legacy


def _observe(tick, cfg):
    from .auto_store import ScopeChanged

    try:
        found = tick.provider.discover(cfg)
    except Exception as exc:
        return tick._fail("incomplete_discovery", exc)
    if not isinstance(found, (list, tuple)) or not all(isinstance(u, str) and u for u in found):
        return tick._fail("incomplete_discovery")
    urls = sorted(dict.fromkeys(found))
    tick.summary["discovered"] = len(urls)
    for url in urls:
        try:
            tick._cp()
            snap = tick.inspect(url, cfg)
            tick._cp()
        except ScopeChanged:
            return tick._fail("scope_changed")
        if snap is not None:
            flags = {k: snap.get(k) is True for k in "eligible approved need_rebase ci_passed mergeable merged".split()}
            tick.rec(url, "observed", sha=snap.get("sha"), target_branch=snap.get("target_branch"), target_drift=snap.get("target_branch") != cfg.get("target_branch"), threads=sorted((_threads(snap.get("threads")) or {}).keys()), **flags)
    try:
        tick._cp()
    except ScopeChanged:
        return tick._fail("scope_changed")
    return tick.summary


def _readback(tick, url, row, snap, pending, cfg):
    action = pending.get("action")
    current = _threads(snap.get("threads")) or {}
    ptarget = pending.get("target_branch")
    if ptarget and snap.get("target_branch") != ptarget:
        tick.rec(url, "skipped", reason="target_mismatch")
        return
    psha = pending.get("sha") if isinstance(pending.get("sha"), str) else row.get("sha")
    pthreads = _threads(pending.get("threads"))
    if pthreads is None:
        stored = _stored_threads(row)
        pthreads = stored if isinstance(stored, dict) else None
    if action == "rebase":
        return tick.rb_rebase(url, row, snap, current, psha, pthreads, cfg)
    if action == "resolve":
        return tick.rb_resolve(url, row, snap, current, pending, psha, pthreads, cfg)
    if action == "merge":
        if not (isinstance(psha, str) and psha and snap.get("sha") == psha) or (
                pthreads is not None and current != pthreads):
            return tick.pause(url, "unexpected_change")
        if snap.get("merged") is True:
            tick.merged(url, snap)
            return tick.rec(url, "pending_applied", action="merge")
        if snap.get("eligible") is not True:
            return tick.pause(url, "unexpected_change")
        tick._u(url, pending=None)
        tick.audit(url, "pending_not_applied")
        return tick.rec(url, "pending_not_applied", action="merge")
    tick.rec(url, "pending_unknown", action=str(action))
    tick.pause(url, "unknown_pending")
