"""Unknown-first, target-constrained, evidence-gated stuck job recovery (AC4)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from ._foundation import bridge, bridge_wait, job_ownership, job_reconciliation, lenovo_worker, worker_proc
from .bridge_ops import _build_receipt_from_payload, _check_cross_target_op
from .config import has_local_pid_authority, load_target_key
from .models import EXIT_INVALID, EXIT_OK, EXIT_REFUSED, EXIT_UNKNOWN, TLanError, build_next_actions, validate_job_id
from .state import StateStore


def recover_target_operation(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
    job_id: str | None = None,
    plan: bool = False,
    settle_crash: bool = False,
) -> tuple[dict[str, Any], int]:
    """Recover stuck/unknown operation by checking original ID/state first; never blindly replays."""
    target = cfg["target"]
    if not op_id and not job_id:
        raise TLanError("recovery_id_required", "Provide --op-id and/or --job-id to recover", exit_code=EXIT_INVALID)

    rec: dict[str, Any] | None = None
    if op_id:
        _check_cross_target_op(store, op_id)
        rec = store.get_operation(op_id)
        if rec is None:
            raise TLanError("op_not_found", f"No operation {op_id!r} in target {target!r}", exit_code=EXIT_INVALID)
        if job_id and not rec.get("job_id"):
            raise TLanError("job_op_mismatch", f"--op-id {op_id} has no bound job", exit_code=EXIT_INVALID)
        if rec and rec.get("job_id"):
            bound_jid = str(rec["job_id"])
            if job_id and validate_job_id(job_id) != bound_jid:
                raise TLanError(
                    "target_or_id_mismatch",
                    f"--job-id {job_id} mismatches --op-id {op_id} bound job {bound_jid}",
                    exit_code=EXIT_INVALID,
                )
            job_id = bound_jid

    clean_job_id = validate_job_id(job_id or "")
    key = load_target_key(cfg)
    queue_dir = Path(cfg["queue_dir"])
    if not queue_dir.is_dir() or not (queue_dir / "jobs").is_dir() or not (queue_dir / "results").is_dir():
        raise TLanError("queue_missing", f"Queue unavailable for target {target!r} at {queue_dir}", exit_code=EXIT_INVALID)

    # 1. Check original operation FIRST via signed queue readback; never blindly replay.
    status_obj = bridge_wait.job_status(str(queue_dir), key, clean_job_id)
    outcome = status_obj.get("outcome")

    if outcome == bridge_wait.FINISHED:
        payload = bridge_wait.peek_result(str(queue_dir), key, clean_job_id)
        if payload is not None:
            receipt, rc = _build_receipt_from_payload(
                command="recover",
                target=target,
                op_id=op_id or clean_job_id,
                job_id=clean_job_id,
                payload=payload,
                resumed=True,
            )
            receipt["original_checked_first"] = True
            receipt["recovery_action"] = "adopted_verified_result"
            receipt["resubmit_performed"] = False
            if op_id:
                store.upsert_operation(
                    op_id,
                    {
                        "status": "completed" if rc == EXIT_OK else "failed",
                        "exit_code": rc,
                        "job_id": clean_job_id,
                        "lan_job_status": status_obj,
                        "raw_result": payload,
                    },
                )
            return receipt, rc

    if outcome == bridge_wait.REFUSED:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_REFUSED,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "refused_unverifiable",
                "resubmit_performed": False,
                "lan_job_status": status_obj,
                "next_actions": [],
            },
            EXIT_REFUSED,
        )

    # 2. Check whether job is unclaimed in queue (worker down/stalled before claim).
    prepared = lenovo_worker._prepare_job(queue_dir, key, clean_job_id)
    if isinstance(prepared, str):
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_UNKNOWN,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "job_missing_or_unprepared",
                "resubmit_performed": False,
                "lan_job_status": status_obj,
                "next_actions": build_next_actions(
                    [{"kind": "status", "command": f"t-lan status --target {target} --job-id {clean_job_id}", "reason": "Verify original id before any action", "args": {"target": target, "job_id": clean_job_id}}]
                ),
            },
            EXIT_UNKNOWN,
        )

    local_authority = has_local_pid_authority(cfg)
    try:
        claim = job_ownership.read_claim(queue_dir, prepared, bridge, key)
    except (bridge.JobNotFoundError, FileNotFoundError):
        # Unclaimed queued job: never resubmit; instruct caller to verify/start worker & canary.
        ws_cmd = f"t-lan worker-start --target {target}" if local_authority else f"t-lan worker-start --target {target} --via <secondary>"
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_UNKNOWN,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "queued_unclaimed_start_worker",
                "resubmit_performed": False,
                "lock_preserved": True,
                "lan_job_status": status_obj,
                "next_actions": build_next_actions(
                    [
                        {"kind": "worker-start", "command": ws_cmd, "reason": "Start target worker without duplicating queued job", "args": {"target": target}},
                        {"kind": "wait", "command": f"t-lan wait --target {target} --job-id {clean_job_id}", "reason": "Observe original job once worker is running", "args": {"target": target, "job_id": clean_job_id}},
                    ]
                ),
            },
            EXIT_UNKNOWN,
        )
    except Exception as exc:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_REFUSED,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "refused_invalid_claim",
                "resubmit_performed": False,
                "lock_preserved": True,
                "detail": str(exc),
                "lan_job_status": status_obj,
                "next_actions": [],
            },
            EXIT_REFUSED,
        )

    owner = claim["owner"]
    owner_auth = owner.get("pid_authority") or owner.get("host")
    if not local_authority or (owner_auth and str(owner_auth) != str(cfg.get("pid_authority"))):
        via_flag = " --via <secondary>"
        mode_flag = " --settle-crash" if settle_crash else (" --plan" if plan else "")
        raise TLanError(
            "host_authority_refused",
            (
                f"Refused host-local PID inspection/settlement for {target!r} job {clean_job_id}: "
                f"caller ({cfg.get('caller_host')}/{cfg.get('caller_pid_authority')}) lacks execution host PID authority "
                f"({cfg.get('execution_host')}/{cfg.get('pid_authority')})"
            ),
            exit_code=EXIT_INVALID,
            hint="Relay recovery through a healthy secondary target with `--via <secondary>` so process-table checks and reconciliation execute on Lenovo",
            details={
                "target": target,
                "job_id": clean_job_id,
                "op_id": op_id,
                "recovery_action": "refused_wrong_host_authority",
                "lock_preserved": True,
                "resubmit_performed": False,
                "caller_host": cfg.get("caller_host"),
                "execution_host": cfg.get("execution_host"),
                "caller_pid_authority": cfg.get("caller_pid_authority"),
                "pid_authority": cfg.get("pid_authority"),
                "observed_owner": owner,
            },
            next_actions=build_next_actions(
                [
                    {
                        "kind": "recover-via",
                        "command": f"t-lan recover --target {target} --job-id {clean_job_id}{via_flag}{mode_flag}",
                        "reason": "Execute host-local PID verification and settlement on Lenovo via healthy secondary",
                        "args": {"target": target, "job_id": clean_job_id, "settle_crash": settle_crash},
                    }
                ]
            ),
        )

    owner_pid = int(owner["pid"])
    if worker_proc.is_alive(owner_pid):
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_UNKNOWN,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "refused_owner_active",
                "resubmit_performed": False,
                "lock_preserved": True,
                "observed_owner": owner,
                "lan_job_status": status_obj,
                "next_actions": build_next_actions(
                    [{"kind": "wait", "command": f"t-lan wait --target {target} --job-id {clean_job_id}", "reason": f"Claim owner pid {owner_pid} still active; wait on same id", "args": {"target": target, "job_id": clean_job_id}}]
                ),
            },
            EXIT_UNKNOWN,
        )

    try:
        start = job_ownership.read_start(queue_dir, prepared, claim["generation"], bridge, key)
    except Exception as exc:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_UNKNOWN,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "refused_no_durable_start",
                "resubmit_performed": False,
                "lock_preserved": True,
                "detail": str(exc),
                "lan_job_status": status_obj,
                "next_actions": [],
            },
            EXIT_UNKNOWN,
        )

    child_pid = int(start["child_pid"])
    tree_alive = job_reconciliation._claimed_tree_alive(child_pid)
    if tree_alive:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": EXIT_UNKNOWN,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "recovery_action": "refused_child_tree_active",
                "resubmit_performed": False,
                "lock_preserved": True,
                "observed_owner": owner,
                "child_pid": child_pid,
                "lan_job_status": status_obj,
                "next_actions": build_next_actions(
                    [{"kind": "wait", "command": f"t-lan wait --target {target} --job-id {clean_job_id}", "reason": f"Claimed child tree {child_pid} still active", "args": {"target": target, "job_id": clean_job_id}}]
                ),
            },
            EXIT_UNKNOWN,
        )

    if plan or not settle_crash:
        # Plan mode or inspection-only without explicit --settle-crash still proves eligibility without mutating queue.
        action = "planned_crash_settlement" if plan else "ready_to_settle_crash"
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True if plan else False,
                "exit_code": EXIT_OK if plan else EXIT_UNKNOWN,
                "planned": plan,
                "command": "recover",
                "target": target,
                "op_id": op_id,
                "job_id": clean_job_id,
                "original_checked_first": True,
                "eligible_for_crash_settlement": True,
                "recovery_action": action,
                "resubmit_performed": False,
                "lock_preserved": True,
                "claim_generation": claim["generation"],
                "observed_owner": owner,
                "child_pid": child_pid,
                "tree_absent": True,
                "lan_job_status": status_obj,
                "next_actions": build_next_actions(
                    [{"kind": "recover", "command": f"t-lan recover --target {target} --job-id {clean_job_id} --settle-crash", "reason": "Seal canonical lenovo-job-reconciliation/2 non-success result and release ownership", "args": {"target": target, "job_id": clean_job_id, "settle_crash": True}}]
                ),
            },
            EXIT_OK if plan else EXIT_UNKNOWN,
        )

    # 3. Execute evidence-gated crash reconciliation via canonical worker reconciler.
    proof = {
        "schema": job_reconciliation.PROOF_SCHEMA,
        "kind": "reconciliation",
        "id": clean_job_id,
        "claim_generation": claim["generation"],
        "job_envelope_sha256": prepared.envelope_sha256,
        "resources": list(prepared.resources),
        "evidence": {
            "schema": job_reconciliation.EVIDENCE_SCHEMA,
            "owner": owner,
            "child_pid": child_pid,
            "tree_absent": True,
            "observer": f"t-lan:{target}",
            "observed_at": lenovo_worker._now(),
        },
    }
    sealed_proof = bridge.seal(proof, key)
    with tempfile.TemporaryDirectory() as tmp:
        proof_path = Path(tmp) / f"{clean_job_id}.proof.json"
        proof_path.write_bytes(sealed_proof)
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = job_reconciliation.reconcile(
                queue_dir,
                key,
                clean_job_id,
                proof_path,
                bridge,
                lenovo_worker._prepare_job,
                lenovo_worker._seal_result,
                lenovo_worker._now,
                lenovo_worker.WORKER_SCHEMA,
            )

    if rc != 0:
        raise TLanError(
            "reconcile_failed",
            f"Canonical crash reconciliation refused for job {clean_job_id}: {err_buf.getvalue().strip()}",
            exit_code=EXIT_UNKNOWN,
            details={"target": target, "job_id": clean_job_id},
        )

    settled_result = bridge_wait.peek_result(str(queue_dir), key, clean_job_id) or {}
    if op_id:
        store.upsert_operation(
            op_id,
            {
                "status": "failed",
                "terminal_outcome": settled_result.get("termination") or "unknown",
                "reconciled": True,
                "exit_code": EXIT_UNKNOWN,
                "job_id": clean_job_id,
                "raw_result": settled_result,
            },
        )

    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "exit_code": EXIT_OK,
            "command": "recover",
            "target": target,
            "op_id": op_id,
            "job_id": clean_job_id,
            "original_checked_first": True,
            "recovery_action": "crash_settled_non_success",
            "recovery_settled": True,
            "resubmit_performed": False,
            "job_terminal_outcome": settled_result.get("termination") or "unknown",
            "job_status": settled_result.get("status") or "error",
            "release_published": (queue_dir / "releases" / f"{clean_job_id}.json").is_file(),
            "next_actions": build_next_actions(
                [
                    {"kind": "worker-start", "command": f"t-lan worker-start --target {target}", "reason": "Start target worker after crash settlement", "args": {"target": target}},
                    {"kind": "canary", "command": f"t-lan canary --target {target}", "reason": "Verify queue accepts and executes signed canary job", "args": {"target": target}},
                ]
            ),
        },
        EXIT_OK,
    )
