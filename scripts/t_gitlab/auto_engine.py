from .auto_engine_helpers import _BAD, _Pause, _manual_waiting, _merge_pending, _mr_lock, _observe, _paused_blocked, _raw, _readback, _refresh_blocked, _skip_absent, _stored_pending, _stored_threads, _threads, _valid_snap
from .auto_feedback import profile_fingerprint as _pf
from .auto_store import ScopeChanged, scope_for_config as _sc

TICK_SECONDS = 300
ENGINE_SCHEMA = "t-gitlab-auto-engine/1"
ACTIVE, PAUSED, MERGED = "active", "paused", "merged"


class _Tick:
    def __init__(self, store, provider, now):
        self.store, self.provider, self.now, self.scope = store, provider, now, None
        self.events = []
        self.summary = {"schema": ENGINE_SCHEMA, "ok": True, "now": now, "enabled": False, "observe_only": False,
                        "discovered": 0, "reconciled": False, "blocked": None, "events": self.events}

    def rec(self, url, event, **fields): self.events.append({"url": url, "event": event, **fields})

    def _g(self, url): return self.store.get(url, **self._kw())
    def _kw(self): return {"scope": self.scope, "expected_profile": self.prof} if hasattr(self.store, "_pguard") else {"scope": self.scope}
    def _u(self, url, **f): return self.store.update(url, **self._kw(), **f)
    def _cp(self):
        if _pf(self.store.config() or {}) != self.prof: raise ScopeChanged()
    def _clr(self, url):
        if hasattr(self.store, "clear_pending") and self.scope is not None:
            self.store.clear_pending(url, scope=self.scope)
        else:
            self.store.update(url, scope=self.scope, pending=None)
    def _e(self, url, kind): return self.store.event(url, kind, self.now, **self._kw())

    def _fail(self, blocked, exc=None):
        if blocked != "scope_changed" and getattr(self, "prof", None) is not None:
            try: self._cp()
            except ScopeChanged: blocked, exc = "scope_changed", None
            except Exception: pass
        self.summary["ok"] = False
        self.summary["blocked"] = blocked
        if exc is not None: self.summary["error"] = type(exc).__name__
        return self.summary

    def audit(self, url, kind):
        try: self._e(url, kind)
        except ScopeChanged: raise
        except Exception: pass

    def pause(self, url, reason):
        self._u(url, status=PAUSED, paused_reason=reason)
        self.audit(url, "paused")
        self.rec(url, "paused", reason=reason)

    def merged(self, url, snap):
        t = _threads(snap.get("threads")) or {}
        self._u(url, pending=None, status=MERGED, paused_reason=None, sha=snap.get("sha"), threads=_raw(t), absent_since=None)
        self.audit(url, "merged")
        self.rec(url, "merged")

    def may_write(self, url):
        try:
            if hasattr(self.store, "config_and_row"): cfg, row = self.store.config_and_row(url, **self._kw())
            else:
                cfg = self.store.config() or {}
                if isinstance(cfg, dict) and _pf(cfg) != self.prof: raise ScopeChanged()
                row = self._g(url) or {}
        except ScopeChanged: raise
        except Exception: return None
        if not isinstance(cfg, dict) or not cfg.get("enabled") or cfg.get("observe_only"): return None
        if not isinstance(row, dict) or not row or row.get("excluded") or row.get("absent_since") is not None or row.get("status") in (PAUSED, MERGED):
            return None
        if _manual_waiting(url): return None
        return cfg

    def may_refresh(self, url):
        try:
            if hasattr(self.store, "config_and_row"): cfg, row = self.store.config_and_row(url, **self._kw())
            else:
                cfg = self.store.config() or {}
                if isinstance(cfg, dict) and _pf(cfg) != self.prof: raise ScopeChanged()
                row = self._g(url) or {}
        except ScopeChanged: raise
        except Exception: return None
        if not isinstance(cfg, dict) or not cfg.get("enabled") or cfg.get("observe_only"): return None
        if _refresh_blocked(row, _stored_pending(row)) or _manual_waiting(url): return None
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
        try: self._cp()
        except ScopeChanged: return self._fail("scope_changed")
        return self.summary

    def observe(self, cfg):
        return _observe(self, cfg)

    valid = staticmethod(_valid_snap)
    _skip_absent = staticmethod(_skip_absent)

    def row(self, row):
        url = row.get("url")
        if not isinstance(url, str) or not url: return
        if row.get("excluded"): return self.rec(url, "skipped", reason="excluded")
        pending = _stored_pending(row)
        if _paused_blocked(row, pending): return self.rec(url, "skipped", reason=row.get("status"))
        if self._skip_absent(row, pending): return self.rec(url, "skipped", reason="absent")
        with _mr_lock(url, manual=False) as locked:
            if not locked: return self.rec(url, "skipped", reason="manual_lock")
            fresh = self._g(url)
            if not fresh: return self.rec(url, "skipped", reason="absent")
            if fresh.get("excluded"): return self.rec(url, "skipped", reason="excluded")
            pending = _stored_pending(fresh)
            if _paused_blocked(fresh, pending):
                return self.rec(url, "skipped", reason=fresh.get("status"))
            if self._skip_absent(fresh, pending): return self.rec(url, "skipped", reason="absent")
            try: cfg = self.store.config() or {}
            except Exception: return self.rec(url, "stopped", reason="config_unavailable")
            if _pf(cfg) != self.prof: raise ScopeChanged()
            if not cfg.get("enabled") or cfg.get("observe_only"):
                return self.rec(url, "stopped", reason="disabled_or_observe_only")
            snap = self.inspect(url, cfg)
            if snap is None: return
            self._cp()
            if snap.get("transient") is True and pending is None:
                return self.rec(url, "waiting", reason="transient_snapshot")
            if not self.valid(snap): return self.pause(url, "unexpected_snapshot")
            if snap.get("target_branch") != cfg.get("target_branch"):
                if pending is None and not fresh.get("sha"):
                    return self.rec(url, "skipped", reason="target_mismatch")
                return self.pause(url, "target_drift")
            if pending is not None: return self.readback(url, fresh, snap, pending, cfg)
            self.flow(url, fresh, snap, cfg, can_resolve=True)

    def readback(self, url, row, snap, pending, cfg):
        return _readback(self, url, row, snap, pending, cfg)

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
        stored_all, all_t = _stored_threads({"threads": row.get("all_threads")}), _threads(snap.get("all_threads"))
        if stored_all is _BAD or (stored_all is not None and all_t is not None and all_t != stored_all):
            return self.pause(url, "unexpected_change")
        if snap.get("merged") is True:
            self.merged(url, snap)
            return self.rec(url, "pending_applied", action="rebase")
        u = {"pending": None, "status": ACTIVE, "paused_reason": None, "sha": snap.get("sha"), "threads": _raw(current)}
        if isinstance(snap.get("all_threads"), dict): u["all_threads"] = _raw(_threads(snap["all_threads"]) or {})
        self._u(url, **u)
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
        stored_all = _stored_threads({"threads": row.get("all_threads")})
        all_t = _threads(snap.get("all_threads")) or {}
        exp = (_threads(pending.get("threads")) or {}).get(did)
        other_mismatch = stored_all is not None and {k: v for k, v in all_t.items() if k != did} != {k: v for k, v in stored_all.items() if k != did}
        if stored_all is _BAD or not isinstance(exp, str) or all_t.get(did) != exp or other_mismatch:
            return self.pause(url, "unexpected_change")
        u = {"pending": None, "status": ACTIVE, "paused_reason": None, "sha": snap.get("sha"), "threads": _raw(current)}
        if isinstance(snap.get("all_threads"), dict): u["all_threads"] = _raw(_threads(snap["all_threads"]) or {})
        self._u(url, **u)
        self.audit(url, "pending_applied")
        self.rec(url, "pending_applied", action="resolve", discussion_id=did)
        self.flow(url, self._g(url) or row, snap, cfg, can_resolve=True)

    def flow(self, url, row, snap, cfg, *, can_resolve):
        if snap.get("transient") is True:
            return self.rec(url, "waiting", reason="transient_snapshot")
        if not self.valid(snap): return self.pause(url, "unexpected_snapshot")
        current = _threads(snap.get("threads")) or {}
        if snap.get("target_branch") != cfg.get("target_branch"): return self.pause(url, "target_drift")
        if snap.get("merged") is True: return self.merged(url, snap)
        stored = _stored_threads(row)
        stored_all = _stored_threads({"threads": row.get("all_threads")})
        all_cur = _threads(snap.get("all_threads"))
        if stored is _BAD or stored_all is _BAD: return self.pause(url, "unexpected_state")
        if (stored is not None and stored != current) or (stored_all is not None and all_cur is not None and stored_all != all_cur):
            return self.pause(url, "threads_changed")
        old_sha = row.get("sha")
        sha_changed = isinstance(old_sha, str) and bool(old_sha) and old_sha != snap.get("sha")
        legacy_sha_pause = row.get("status") == PAUSED and row.get("paused_reason") == "sha_changed"
        if sha_changed or legacy_sha_pause:
            if self.may_refresh(url) is None:
                return self.rec(url, "skipped", reason="guard")
            updates = {}
            if row.get("sha") != snap.get("sha"): updates["sha"] = snap.get("sha")
            if stored is None or stored != current: updates["threads"] = _raw(current)
            if all_cur is not None and (stored_all is None or stored_all != all_cur): updates["all_threads"] = _raw(all_cur)
            updates["status"] = ACTIVE
            if row.get("paused_reason") is not None: updates["paused_reason"] = None
            self._u(url, **updates)
            return self.rec(url, "waiting", reason="sha_changed")
        updates = {}
        if row.get("sha") != snap.get("sha"): updates["sha"] = snap.get("sha")
        if stored is None or stored != current: updates["threads"] = _raw(current)
        if all_cur is not None and (stored_all is None or stored_all != all_cur): updates["all_threads"] = _raw(all_cur)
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
                try: cfg = self.may_write(url)
                except ScopeChanged:
                    self._clr(url)
                    raise
                if cfg is None:
                    self._clr(url)
                    return skip("guard")

                drifted = [False]

                def guard():
                    try: return self.may_write(url) is not None
                    except ScopeChanged:
                        drifted[0] = True
                        return False

                try:
                    ok = self.provider.perform(action, url, cfg, snap, discussion_id=did, guard=guard)
                except ScopeChanged: raise
                except Exception as exc:
                    code, det = getattr(exc, "code", None), getattr(exc, "details", None)
                    unatt = isinstance(det, dict) and det.get("mutation_attempted") is False
                    if code in ("auto_threads_changed", "auto_thread_changed", "auto_head_drift", "auto_target_drift"):
                        if unatt: self._clr(url)
                        reason = "target_drift" if code == "auto_target_drift" else ("threads_changed" if unatt and code in ("auto_threads_changed", "auto_thread_changed") else "unexpected_change")
                        self.pause(url, reason)
                        return ("paused", None)
                    if code == "auto_cancelled" or unatt:
                        self._clr(url)
                        if drifted[0]: raise ScopeChanged()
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
        try: fc = self.store.config() or {}
        except Exception: return
        if _pf(fc) != self.prof: raise ScopeChanged()
        if not fc.get("enabled") or fc.get("observe_only"): return self.rec(url, "stopped", reason="disabled_or_observe_only")
        f = self.inspect(url, fc)
        if f is None: return
        self._cp()
        self.flow(url, self._g(url) or row, f, fc, can_resolve=False)

    def resolve_one(self, url, snap, did):
        pre = _threads(snap.get("threads")) or {}
        exp = {k: v for k, v in pre.items() if k != did}

        def after(cfg):
            try: fresh = self.provider.inspect(url, cfg)
            except Exception as exc: raise RuntimeError("post_resolve_inspect") from exc
            if not isinstance(fresh, dict) or not self.valid(fresh): raise _Pause("unexpected_snapshot")
            if fresh.get("target_branch") != cfg.get("target_branch"): raise _Pause("target_drift")
            pre_all, fresh_all = _threads(snap.get("all_threads")), _threads(fresh.get("all_threads"))
            all_bad = pre_all is not None and fresh_all is not None and (
                {k: v for k, v in fresh_all.items() if k != did} != {k: v for k, v in pre_all.items() if k != did}
                or (did in fresh_all and fresh_all[did] != pre_all.get(did, pre.get(did)))
            )
            if fresh.get("sha") != snap.get("sha") or _threads(fresh.get("threads")) != exp or all_bad:
                raise _Pause("unexpected_change")
            u = {"pending": None, "status": ACTIVE, "paused_reason": None, "sha": fresh.get("sha"), "threads": _raw(exp)}
            if isinstance(fresh.get("all_threads"), dict): u["all_threads"] = _raw(_threads(fresh["all_threads"]) or {})
            self._u(url, **u)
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
