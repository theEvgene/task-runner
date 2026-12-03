"""Non-mutating multi-queue diagnostics preserving strict independence between targets."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from ._foundation import bridge, bridge_wait, job_ownership, worker_proc
from .config import has_local_pid_authority, load_target_key
from .models import EXIT_INVALID, EXIT_OK, TLanError, build_next_actions
from .state import StateStore


def _inspect_worker_role(state_dir: Path, role: str) -> dict[str, Any]:
    pid_file = state_dir / f"{role}.pid"
    starting = (state_dir / f"{role}.starting").exists()
    try:
        rec = worker_proc.read_pid_file(pid_file)
    except (ValueError, OSError) as exc:
        return {"present": True, "alive": False, "corrupt": True, "detail": str(exc), "starting": starting}
    if rec is None:
        return {"present": False, "alive": False, "pid": None, "starting": starting}
    pid = rec.get("pid")
    alive = isinstance(pid, int) and not isinstance(pid, bool) and worker_proc.is_alive(pid)
    return {
        "present": True,
        "alive": alive,
        "pid": pid,
        "starting": starting,
        "binding": rec.get("binding"),
    }


def _norm_path(value: str | None) -> str | None:
    if not value:
        return None
    return os.path.normcase(os.path.abspath(str(Path(value).resolve())))


def diagnose_one_target(cfg: dict[str, Any], *, state_dir_override: str | None = None) -> dict[str, Any]:
    """Read-only diagnostics for one target queue, key custody, worker state, and retained claims."""
    target = cfg["target"]
    queue_dir = Path(cfg["queue_dir"])
    jobs_dir = queue_dir / "jobs"
    results_dir = queue_dir / "results"
    claims_dir = queue_dir / "claims"
    queue_ok = queue_dir.is_dir() and jobs_dir.is_dir() and results_dir.is_dir()
    local_authority = has_local_pid_authority(cfg)

    key_bytes: bytes | None = None
    key_ok = False
    key_error: str | None = None
    try:
        key_bytes = load_target_key(cfg)
        key_ok = True
    except TLanError as exc:
        key_error = f"{exc.code}: {exc.message}"

    pending_ids: list[str] = []
    retained_claims: list[dict[str, Any]] = []
    if queue_ok:
        pending_ids = job_ownership.pending(queue_dir)
        if claims_dir.is_dir() and key_bytes is not None:
            for cfile in sorted(claims_dir.glob("*.json")):
                jid = cfile.stem
                if len(jid) != 32 or any(ch not in "0123456789abcdef" for ch in jid):
                    continue
                if (results_dir / cfile.name).is_file():
                    continue
                try:
                    st = bridge_wait.job_status(str(queue_dir), key_bytes, jid)
                except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, OSError) as exc:
                    retained_claims.append(
                        {
                            "job_id": jid,
                            "status_outcome": "refused",
                            "owner": None,
                            "owner_alive": False if local_authority else None,
                            "recoverable": False,
                            "error": str(exc),
                        }
                    )
                    continue
                owner = st.get("observedOwner") or {}
                owner_pid = owner.get("pid")
                if local_authority:
                    owner_alive: bool | None = isinstance(owner_pid, int) and worker_proc.is_alive(owner_pid)
                    recoverable: bool | None = st.get("outcome") == bridge_wait.WAITING and not owner_alive
                else:
                    owner_alive = None
                    recoverable = None
                retained_claims.append(
                    {
                        "job_id": jid,
                        "status_outcome": st.get("outcome"),
                        "owner": owner or None,
                        "owner_alive": owner_alive,
                        "recoverable": recoverable,
                    }
                )

    worker_state_info: dict[str, Any] | None = None
    if local_authority and cfg.get("worker_state_dir"):
        wdir = Path(str(cfg["worker_state_dir"]))
        worker_state_info = {
            "state_dir": str(wdir),
            "worker": _inspect_worker_role(wdir, "worker"),
            "cleaner": _inspect_worker_role(wdir, "cleaner"),
        }
    elif not local_authority and (cfg.get("lenovo_worker_state_dir") or cfg.get("worker_state_dir")):
        worker_state_info = {
            "pid_observable_locally": False,
            "execution_host": cfg.get("execution_host"),
            "note": "Worker PID state resides on Lenovo execution host; pass --via <secondary> to inspect remotely",
        }

    store = StateStore(state_dir_override or cfg.get("state_dir"), target=target)
    if not queue_ok or not key_ok:
        health = "unavailable"
    elif retained_claims and (
        any(c.get("recoverable") for c in retained_claims)
        or (not local_authority and len(retained_claims) > 0)
    ):
        health = "stalled" if local_authority else "needs_remote_check"
    elif local_authority and pending_ids and worker_state_info and not worker_state_info["worker"].get("alive"):
        health = "stalled"
    else:
        health = "ready"

    return {
        "target": target,
        "health": health,
        "pid_observable_locally": local_authority,
        "caller_host": cfg.get("caller_host"),
        "execution_host": cfg.get("execution_host"),
        "queue_dir": str(queue_dir),
        "queue_present": queue_ok,
        "key_usable": key_ok,
        "key_error": key_error,
        "pending_count": len(pending_ids),
        "pending_job_ids": pending_ids[:20],
        "retained_claims": retained_claims[:20],
        "worker_state": worker_state_info,
        "op_state_file": str(store.path),
    }


def diagnose_targets(
    cfgs: list[dict[str, Any]],
    *,
    state_dir_override: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Diagnose one or multiple queues independently; a stalled queue never blocks diagnostics of others."""
    reports = [diagnose_one_target(cfg, state_dir_override=state_dir_override) for cfg in cfgs]

    # Verify queue/state/worker isolation across configured targets.
    isolation_conflicts: list[dict[str, Any]] = []
    seen_queues: dict[str, str] = {}
    seen_op_stores: dict[str, str] = {}
    seen_worker_states: dict[str, str] = {}

    for cfg, rep in zip(cfgs, reports):
        t = cfg["target"]
        qn = _norm_path(cfg["queue_dir"])
        if qn:
            if qn in seen_queues:
                isolation_conflicts.append({"kind": "shared_queue_dir", "targets": [seen_queues[qn], t]})
            else:
                seen_queues[qn] = t
        on = _norm_path(rep["op_state_file"])
        if on:
            if on in seen_op_stores:
                isolation_conflicts.append({"kind": "shared_op_state_file", "targets": [seen_op_stores[on], t]})
            else:
                seen_op_stores[on] = t
        wn = _norm_path(cfg.get("lenovo_worker_state_dir") or cfg.get("worker_state_dir"))
        if wn:
            if wn in seen_worker_states:
                isolation_conflicts.append({"kind": "shared_worker_state_dir", "targets": [seen_worker_states[wn], t]})
            else:
                seen_worker_states[wn] = t

    healthy = [r["target"] for r in reports if r["health"] == "ready"]
    degraded = [r["target"] for r in reports if r["health"] != "ready"]

    actions: list[dict[str, Any]] = []
    via_candidate = healthy[0] if healthy else "<secondary>"
    for rep in reports:
        if rep["retained_claims"]:
            first_claim = rep["retained_claims"][0]
            if rep.get("pid_observable_locally"):
                cmd_str = f"t-lan recover --target {rep['target']} --job-id {first_claim['job_id']} --plan"
                args_map = {"target": rep["target"], "job_id": first_claim["job_id"]}
            else:
                cmd_str = f"t-lan recover --target {rep['target']} --job-id {first_claim['job_id']} --via {via_candidate} --plan"
                args_map = {"target": rep["target"], "job_id": first_claim["job_id"], "via": via_candidate}
            actions.append(
                {
                    "kind": f"recover_{rep['target']}",
                    "command": cmd_str,
                    "reason": f"Inspect/recover retained claim on {rep['target']!r}",
                    "args": args_map,
                }
            )
            break

    has_conflicts = len(isolation_conflicts) > 0
    ok = (not has_conflicts) and (len(healthy) > 0 or len(reports) == 0)
    exit_code = EXIT_INVALID if has_conflicts else EXIT_OK
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": ok,
            "exit_code": exit_code,
            "command": "diagnose",
            "isolation_verified": not has_conflicts,
            "isolation_conflicts": isolation_conflicts,
            "healthy_targets": healthy,
            "degraded_targets": degraded,
            "targets": reports,
            "next_actions": build_next_actions(actions),
        },
        exit_code,
    )
