"""Pending-mutation readback transitions for the auto-merge engine."""
from __future__ import annotations

from .auto_engine_helpers import _BAD, _raw, _stored_threads, _threads


def rb_rebase(tick, url, row, snap, current, psha, pthreads, cfg):
    if snap.get("need_rebase") is True:
        same_sha = not psha or snap.get("sha") == psha
        same_threads = pthreads is None or current == pthreads
        if same_sha and same_threads:
            tick._u(url, pending=None)
            tick.audit(url, "pending_not_applied")
            return tick.rec(url, "pending_not_applied", action="rebase")
        return tick.pause(url, "unexpected_change")
    if pthreads is not None and current != pthreads:
        return tick.pause(url, "unexpected_change")
    stored_all, all_t = _stored_threads({"threads": row.get("all_threads")}), _threads(snap.get("all_threads"))
    if stored_all is _BAD or (stored_all is not None and all_t is not None and all_t != stored_all):
        return tick.pause(url, "unexpected_change")
    if snap.get("merged") is True:
        tick.merged(url, snap)
        return tick.rec(url, "pending_applied", action="rebase")
    u = {"pending": None, "status": "active", "paused_reason": None, "sha": snap.get("sha"), "threads": _raw(current)}
    if isinstance(snap.get("all_threads"), dict): u["all_threads"] = _raw(_threads(snap["all_threads"]) or {})
    tick._u(url, **u)
    tick.audit(url, "pending_applied")
    tick.rec(url, "pending_applied", action="rebase")
    tick.flow(url, tick._g(url) or row, snap, cfg, can_resolve=True)


def rb_resolve(tick, url, row, snap, current, pending, psha, pthreads, cfg):
    if psha and snap.get("sha") != psha:
        return tick.pause(url, "unexpected_change")
    did = pending.get("discussion_id")
    if not isinstance(did, str) or not did: return tick.pause(url, "unknown_pending")
    if pthreads is None or not isinstance((_threads(pending.get("threads")) or {}).get(did), str):
        return tick.pause(url, "unexpected_change")
    if did in current:
        if current == pthreads:
            tick._u(url, pending=None)
            tick.audit(url, "pending_not_applied")
            return tick.rec(url, "pending_not_applied", action="resolve", discussion_id=did)
        return tick.pause(url, "unexpected_change")
    expected = {k: v for k, v in pthreads.items() if k != did}
    if current != expected: return tick.pause(url, "unexpected_change")
    stored_all = _stored_threads({"threads": row.get("all_threads")})
    all_t = _threads(snap.get("all_threads")) or {}
    exp = (_threads(pending.get("threads")) or {}).get(did)
    other_mismatch = stored_all is not None and {k: v for k, v in all_t.items() if k != did} != {k: v for k, v in stored_all.items() if k != did}
    if stored_all is _BAD or not isinstance(exp, str) or all_t.get(did) != exp or other_mismatch:
        return tick.pause(url, "unexpected_change")
    u = {"pending": None, "status": "active", "paused_reason": None, "sha": snap.get("sha"), "threads": _raw(current)}
    if isinstance(snap.get("all_threads"), dict): u["all_threads"] = _raw(_threads(snap["all_threads"]) or {})
    tick._u(url, **u)
    tick.audit(url, "pending_applied")
    tick.rec(url, "pending_applied", action="resolve", discussion_id=did)
    tick.flow(url, tick._g(url) or row, snap, cfg, can_resolve=True)
