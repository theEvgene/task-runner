import json

from .auto_feedback import profile_fingerprint as _pf
from .auto_store import ScopeChanged, scope_for_config as _sc

TICK_SECONDS = 300
ENGINE_SCHEMA = "t-gitlab-auto-engine/1"
ACTIVE, PAUSED, MERGED = "active", "paused", "merged"
_BAD = object()


class _Pause(Exception):
    def __init__(self, reason): self.reason = reason


def _mr_lock(url, manual=False):
    from . import auto_lock
    return auto_lock.mr_lock(url, manual=manual)


def _threads(value):
    if not isinstance(value, dict): return None
    try: return {str(k): str(v) for k, v in value.items()}
    except Exception: return None


def _raw(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _stored_threads(row):
    value = row.get("threads")
    if value is None: return None
    if isinstance(value, str):
        try: value = json.loads(value)
        except Exception: return _BAD
    out = _threads(value)
    return out if out is not None else _BAD


def _stored_pending(row):
    value = row.get("pending")
    if value is None or value is False or value == "": return None
    if isinstance(value, str):
        try: value = json.loads(value)
        except Exception: return {"action": value}
    if isinstance(value, dict): return dict(value)
    return {"action": str(value)}


def _merge_pending(pending):
    return isinstance(pending, dict) and pending.get("action") == "merge"


class _Tick:
    def __init__(self, store, provider, now):
        self.store, self.provider, self.now, self.scope = store, provider, now, None
        self.events = []
        self.summary = {"schema": ENGINE_SCHEMA, "ok": True, "now": now, "enabled": False, "observe_only": False,
                        "discovered": 0, "reconciled": False, "blocked": None, "events": self.events}

    def rec(self, url, event, **fields): self.events.append({"url": url, "event": event, **fields})

    def _g(self, url): return self.store.get(url, scope=self.scope)
    def _kw(self): return {"scope": self.scope, "expected_profile": self.prof} if hasattr(self.store, "_pguard") else {"scope": self.scope}
    def _u(self, url, **f): return self.store.update(url, **self._kw(), **f)
    def _e(self, url, kind, now): return self.store.event(url, kind, now, scope=self.scope)

    def _fail(self, blocked, exc=None):
        self.summary["ok"] = False
        self.summary["blocked"] = blocked
        if exc is not None: self.summary["error"] = type(exc).__name__
        return self.summary

    def audit(self, url, kind):
        try: self._e(url, kind, self.now)
        except ScopeChanged: raise
        except Exception: pass

    def pause(self, url, reason):
        self._u(url, status=PAUSED, paused_reason=reason)
        self.audit(url, "paused")
        self.rec(url, "paused", reason=reason)

    def merged(self, url, snap):
        threads = _threads(snap.get("threads")) or {}
        self._u(url, pending=None, status=MERGED, paused_reason=None, sha=snap.get("sha"), threads=_raw(threads), absent_since=None)
        self.audit(url, "merged")
        self.rec(url, "merged")

    def may_write(self, url):
        try:
            cfg = self.store.config() or {}
            if not isinstance(cfg, dict) or not cfg.get("enabled") or cfg.get("observe_only"):
                return None
            row = self._g(url) or {}
        except ScopeChanged: raise
        except Exception: return None
        if not isinstance(row, dict) or not row or row.get("excluded") or row.get("absent_since") is not None or row.get("status") in (PAUSED, MERGED):
            return None
        return cfg

    def inspect(self, url, cfg):
        try: snap = self.provider.inspect(url, cfg)
        except Exception as exc: return self.rec(url, "inspect_error", error=type(exc).__name__)
        return snap if isinstance(snap, dict) else self.rec(url, "inspect_error", error="invalid_snapshot")

    def run(self):
        try: cfg = self.store.config() or {}
        except ScopeChanged: return self._fail("scope_changed")
        except Exception as exc: return self._fail("config_unavailable", exc)
        if not isinstance(cfg, dict): cfg = {}
        self.scope = self.summary["scope"] = _sc(cfg)
        self.prof = self.summary["profile"] = _pf(cfg)
        self.summary["enabled"], self.summary["observe_only"] = bool(cfg.get("enabled")), bool(cfg.get("observe_only"))
        if not cfg.get("enabled"):
            self.rec("", "disabled")
            return self.summary
        if cfg.get("observe_only"): return self.observe(cfg)
        try: found = self.provider.discover(cfg)
        except Exception as exc:
            self.rec("", "discovery_incomplete", error=type(exc).__name__)
            return self._fail("incomplete_discovery", exc)
        if not isinstance(found, (list, tuple)) or not all(isinstance(u, str) and u for u in found):
            self.rec("", "discovery_incomplete", error="invalid_discovery")
            return self._fail("incomplete_discovery")
        urls = list(dict.fromkeys(found))
        self.summary["discovered"] = len(urls)
        try: self.store.reconcile(urls, self.now, **self._kw())
        except ScopeChanged: return self._fail("scope_changed")
        except Exception as exc: return self._fail("reconcile_failed", exc)
        self.summary["reconciled"] = True
        try: rows = self.store.rows(scope=self.scope) or []
        except ScopeChanged: return self._fail("scope_changed")
        except Exception as exc: return self._fail("rows_unavailable", exc)
        for row in sorted((r for r in rows if isinstance(r, dict)), key=lambda r: str(r.get("url") or "")):
            try: self.row(row)
            except ScopeChanged: return self._fail("scope_changed")
            except Exception as exc:
                self.rec(str(row.get("url") or ""), "row_error", error=type(exc).__name__)
        return self.summary

    def observe(self, cfg):
        try: found = self.provider.discover(cfg)
        except Exception as exc: return self._fail("incomplete_discovery", exc)
        if not isinstance(found, (list, tuple)) or not all(isinstance(u, str) and u for u in found):
            return self._fail("incomplete_discovery")
        urls = sorted(dict.fromkeys(found))
        self.summary["discovered"] = len(urls)
        for url in urls:
            snap = self.inspect(url, cfg)
            if snap is not None:
                flags = {k: snap.get(k) is True for k in "eligible approved need_rebase ci_passed mergeable merged".split()}
                self.rec(url, "observed", sha=snap.get("sha"), target_branch=snap.get("target_branch"), target_drift=snap.get("target_branch") != cfg.get("target_branch"), threads=sorted((_threads(snap.get("threads")) or {}).keys()), **flags)
        return self.summary

    @staticmethod
    def valid(snap):
        s, t = snap.get("sha"), snap.get("target_branch")
        return bool(isinstance(s, str) and s and isinstance(t, str) and t and _threads(snap.get("threads")) is not None)

    @staticmethod
    def _skip_absent(row, pending):
        return row.get("absent_since") is not None and not _merge_pending(pending)

    def row(self, row):
        url = row.get("url")
        if not isinstance(url, str) or not url: return
        if row.get("excluded"): return self.rec(url, "skipped", reason="excluded")
        if row.get("status") in (PAUSED, MERGED): return self.rec(url, "skipped", reason=row.get("status"))
        if self._skip_absent(row, _stored_pending(row)): return self.rec(url, "skipped", reason="absent")
        with _mr_lock(url, manual=False) as locked:
            if not locked: return self.rec(url, "skipped", reason="manual_lock")
            fresh = self._g(url)
            if not fresh: return self.rec(url, "skipped", reason="absent")
            if fresh.get("excluded"): return self.rec(url, "skipped", reason="excluded")
            if fresh.get("status") in (PAUSED, MERGED):
                return self.rec(url, "skipped", reason=fresh.get("status"))
            pending = _stored_pending(fresh)
            if self._skip_absent(fresh, pending): return self.rec(url, "skipped", reason="absent")
            try: cfg = self.store.config() or {}
            except Exception: return self.rec(url, "stopped", reason="config_unavailable")
            if _pf(cfg) != self.prof: raise ScopeChanged()
            if not cfg.get("enabled") or cfg.get("observe_only"):
                return self.rec(url, "stopped", reason="disabled_or_observe_only")
            snap = self.inspect(url, cfg)
            if snap is None: return
            if not self.valid(snap): return self.pause(url, "unexpected_snapshot")
            if snap.get("target_branch") != cfg.get("target_branch"):
                return self.pause(url, "target_drift")
            if pending is not None: return self.readback(url, fresh, snap, pending, cfg)
            self.flow(url, fresh, snap, cfg, can_resolve=True)

    def readback(self, url, row, snap, pending, cfg):
        action = pending.get("action")
        current = _threads(snap.get("threads")) or {}
        ptarget = pending.get("target_branch")
        if ptarget and snap.get("target_branch") != ptarget:
            return self.pause(url, "target_drift")
        psha = pending.get("sha") if isinstance(pending.get("sha"), str) else row.get("sha")
        pthreads = _threads(pending.get("threads"))
        if pthreads is None:
            stored = _stored_threads(row)
            pthreads = stored if isinstance(stored, dict) else None
        if action == "rebase":
            return self.rb_rebase(url, row, snap, current, psha, pthreads, cfg)
        if action == "resolve":
            return self.rb_resolve(url, row, snap, current, pending, psha, pthreads, cfg)
        if action == "merge":
            if not (isinstance(psha, str) and psha and snap.get("sha") == psha) or (
                    pthreads is not None and current != pthreads):
                return self.pause(url, "unexpected_change")
            if snap.get("merged") is True:
                self.merged(url, snap)
                return self.rec(url, "pending_applied", action="merge")
            self._u(url, pending=None)
            self.audit(url, "pending_not_applied")
            return self.rec(url, "pending_not_applied", action="merge")
        self.rec(url, "pending_unknown", action=str(action))
        self.pause(url, "unknown_pending")

    def rb_rebase(self, url, row, snap, current, psha, pthreads, cfg):
        if snap.get("need_rebase") is True:
            same_sha = not psha or snap.get("sha") == psha
            same_threads = pthreads is None or current == pthreads
            if same_sha and same_threads:
                self._u(url, pending=None)
                self.audit(url, "pending_not_applied")
                return self.rec(url, "pending_not_applied", action="rebase")
            return self.pause(url, "unexpected_change")
        if pthreads is not None and current != pthreads:
            return self.pause(url, "unexpected_change")
        if snap.get("merged") is True:
            self.merged(url, snap)
            return self.rec(url, "pending_applied", action="rebase")
        self._u(url, pending=None, status=ACTIVE, paused_reason=None, sha=snap.get("sha"), threads=_raw(current))
        self.audit(url, "pending_applied")
        self.rec(url, "pending_applied", action="rebase")
        self.flow(url, self._g(url) or row, snap, cfg, can_resolve=True)

    def rb_resolve(self, url, row, snap, current, pending, psha, pthreads, cfg):
        if psha and snap.get("sha") != psha:
            return self.pause(url, "unexpected_change")
        did = pending.get("discussion_id")
        if not isinstance(did, str) or not did: return self.pause(url, "unknown_pending")
        if pthreads is None or not isinstance((_threads(pending.get("threads")) or {}).get(did), str):
            return self.pause(url, "unexpected_change")
        if did in current:
            if current == pthreads:
                self._u(url, pending=None)
                self.audit(url, "pending_not_applied")
                return self.rec(url, "pending_not_applied", action="resolve", discussion_id=did)
            return self.pause(url, "unexpected_change")
        expected = {k: v for k, v in pthreads.items() if k != did}
        if current != expected: return self.pause(url, "unexpected_change")
        all_t = _threads(snap.get("all_threads")) or {}
        exp = (_threads(pending.get("threads")) or {}).get(did)
        if not isinstance(exp, str) or all_t.get(did) != exp:
            return self.pause(url, "unexpected_change")
        self._u(url, pending=None, status=ACTIVE, paused_reason=None, sha=snap.get("sha"), threads=_raw(current))
        self.audit(url, "pending_applied")
        self.rec(url, "pending_applied", action="resolve", discussion_id=did)
        self.flow(url, self._g(url) or row, snap, cfg, can_resolve=True)

    def flow(self, url, row, snap, cfg, *, can_resolve):
        if not self.valid(snap): return self.pause(url, "unexpected_snapshot")
        current = _threads(snap.get("threads")) or {}
        if snap.get("target_branch") != cfg.get("target_branch"): return self.pause(url, "target_drift")
        if snap.get("merged") is True: return self.merged(url, snap)
        stored = _stored_threads(row)
        if stored is _BAD: return self.pause(url, "unexpected_state")
        if stored is not None and stored != current: return self.pause(url, "threads_changed")
        old_sha = row.get("sha")
        if isinstance(old_sha, str) and old_sha and old_sha != snap.get("sha"):
            return self.pause(url, "sha_changed")
        updates = {}
        if row.get("sha") != snap.get("sha"): updates["sha"] = snap.get("sha")
        if stored is None or stored != current: updates["threads"] = _raw(current)
        if row.get("status") != ACTIVE: updates["status"] = ACTIVE
        if updates:
            self._u(url, **updates)
            row = {**row, **updates}
        self.rec(url, "observed", eligible=snap.get("eligible") is True,
                 approved=snap.get("approved") is True, threads=len(current),
                 need_rebase=snap.get("need_rebase") is True,
                 ci_passed=snap.get("ci_passed") is True, mergeable=snap.get("mergeable") is True)
        if snap.get("eligible") is not True: return self.rec(url, "waiting", reason="not_eligible")
        if snap.get("approved") is not True: return self.rec(url, "waiting", reason="approval")
        if snap.get("need_rebase") is True: return self.rebase(url, snap)
        if current:
            if not cfg.get("resolve_discussions"): return self.rec(url, "waiting", reason="threads_not_opted_in")
            if not can_resolve: return self.rec(url, "waiting", reason="threads_pending")
            return self.resolve_all(url, row, snap, cfg, current)
        if snap.get("ci_passed") is True and snap.get("mergeable") is True and not current:
            return self.merge(url, snap)
        blockers = [name for name, ok in (("ci", snap.get("ci_passed") is True),
                    ("mergeable", snap.get("mergeable") is True)) if not ok]
        self.rec(url, "waiting", reason=",".join(blockers) or "not_ready")

    def mutate(self, url, action, snap, did, on_success):
        def skip(reason):
            self.rec(url, "skipped", action=action, reason=reason)
            return ("skipped", None)

        if self.may_write(url) is None: return skip("guard")
        try:
            with _mr_lock(url, manual=False) as locked:
                if not locked: return skip("manual_lock")
                cfg = self.may_write(url)
                if cfg is None: return skip("guard")
                if snap.get("target_branch") != cfg.get("target_branch"):
                    self.pause(url, "target_drift")
                    return ("skipped", None)
                marker = {"action": action, "at": self.now, "sha": snap.get("sha"),
                          "target_branch": snap.get("target_branch"),
                          "threads": _threads(snap.get("threads")) or {}}
                if did is not None: marker["discussion_id"] = did
                self._u(url, pending=_raw(marker))
                cfg = self.may_write(url)
                if cfg is None:
                    self._u(url, pending=None)
                    return skip("guard")

                def guard():
                    live = self.may_write(url)
                    return (live is not None and snap.get("target_branch") == live.get("target_branch")
                            and (action != "resolve" or bool(live.get("resolve_discussions"))))

                try:
                    ok = self.provider.perform(action, url, cfg, snap, discussion_id=did, guard=guard)
                except ScopeChanged: raise
                except Exception as exc:
                    code, det = getattr(exc, "code", None), getattr(exc, "details", None)
                    unatt = isinstance(det, dict) and det.get("mutation_attempted") is False
                    if code in ("auto_threads_changed", "auto_thread_changed", "auto_head_drift", "auto_target_drift"):
                        if unatt: self._u(url, pending=None)
                        self.pause(url, "target_drift" if code == "auto_target_drift" else "unexpected_change")
                        return ("paused", None)
                    if code == "auto_cancelled" or unatt:
                        self._u(url, pending=None)
                        return skip("cancelled" if code == "auto_cancelled" else str(code or "rejected"))
                    self.rec(url, "uncertain", action=action, discussion_id=did, error=type(exc).__name__)
                    return ("uncertain", None)
                if ok is not True:
                    self.rec(url, "uncertain", action=action, discussion_id=did, error="not_verified")
                    return ("uncertain", None)
                try: payload = on_success(cfg)
                except ScopeChanged: raise
                except _Pause as exc:
                    self.pause(url, exc.reason)
                    return ("paused", None)
                except Exception as exc:
                    self.rec(url, "uncertain", action=action, error="post_write:" + type(exc).__name__)
                    return ("uncertain", None)
                self.rec(url, "performed", action=action, discussion_id=did)
                return ("done", payload)
        except ScopeChanged: raise
        except Exception as exc:
            self.rec(url, "error", action=action, error=type(exc).__name__)
            return ("error", None)

    def rebase(self, url, snap):
        def after(cfg):
            try: fresh = self.provider.inspect(url, cfg)
            except Exception: return None
            if not isinstance(fresh, dict) or not self.valid(fresh): return None
            if fresh.get("target_branch") != cfg.get("target_branch"):
                self._u(url, status=PAUSED, paused_reason="target_drift")
                return None
            if fresh.get("need_rebase") is True: return None
            fresh_threads = _threads(fresh.get("threads")) or {}
            if fresh_threads != (_threads(snap.get("threads")) or {}):
                self._u(url, status=PAUSED, paused_reason="unexpected_change")
                return None
            self._u(url, pending=None, status=ACTIVE, paused_reason=None,
                    sha=fresh.get("sha"), threads=_raw(fresh_threads))
            self.audit(url, "rebased")
            return {"sha": fresh.get("sha")}

        state, _ = self.mutate(url, "rebase", snap, None, after)
        return state

    def resolve_all(self, url, row, snap, cfg, current):
        working = dict(snap)
        for did in sorted(current.keys()):
            if working.get("approved") is not True: return self.rec(url, "waiting", reason="approval")
            state, fresh = self.resolve_one(url, working, did)
            if state != "done" or not isinstance(fresh, dict): return
            working = fresh
        try: fresh_cfg = self.store.config() or {}
        except Exception: return
        if not fresh_cfg.get("enabled") or fresh_cfg.get("observe_only"):
            return self.rec(url, "stopped", reason="disabled_or_observe_only")
        fresh = self.inspect(url, fresh_cfg)
        if fresh is None: return
        self.flow(url, self._g(url) or row, fresh, fresh_cfg, can_resolve=False)

    def resolve_one(self, url, snap, did):
        pre = _threads(snap.get("threads")) or {}
        exp = {k: v for k, v in pre.items() if k != did}

        def after(cfg):
            try: fresh = self.provider.inspect(url, cfg)
            except Exception as exc: raise RuntimeError("post_resolve_inspect") from exc
            if not isinstance(fresh, dict) or not self.valid(fresh): raise _Pause("unexpected_snapshot")
            if fresh.get("target_branch") != cfg.get("target_branch"): raise _Pause("target_drift")
            if fresh.get("sha") != snap.get("sha") or _threads(fresh.get("threads")) != exp:
                raise _Pause("unexpected_change")
            self._u(url, pending=None, status=ACTIVE, paused_reason=None, sha=fresh.get("sha"), threads=_raw(exp))
            self.audit(url, "resolved")
            return fresh

        state, payload = self.mutate(url, "resolve", snap, did, after)
        if state == "done" and isinstance(payload, dict): return state, payload
        return state, None

    def merge(self, url, snap):
        def after(_cfg):
            t = _threads(snap.get("threads")) or {}
            self._u(url, pending=None, status=MERGED, paused_reason=None, sha=snap.get("sha"), threads=_raw(t), absent_since=None)
            self.audit(url, "merged")
            return True

        return self.mutate(url, "merge", snap, None, after)[0]


def tick(store, provider, now):
    return _Tick(store, provider, now).run()
