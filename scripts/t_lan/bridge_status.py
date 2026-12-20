"""Read-only status check and bounded windowed wait helpers for signed bridge operations."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from ._foundation import bridge, bridge_wait
from .config import load_target_key
from .models import (
    EXIT_FAILED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNKNOWN,
    TLanError,
    build_next_actions,
    redact_secrets,
    validate_job_id,
)
from .queue_metrics_view import queue_metrics_fields
from .state import StateStore, find_op_other_targets


def format_worker_result(payload: dict[str, Any], classification: dict[str, Any], job_id: str) -> dict[str, Any]:
    stdout_text = redact_secrets(str(payload.get("stdout") or ""))
    stderr_text = redact_secrets(str(payload.get("stderr") or ""))
    return {
        "job_id": job_id,
        "status": payload.get("status"),
        "exit_code": payload.get("exit_code"),
        "timed_out": bool(payload.get("timed_out")),
        "output_truncated": bool(payload.get("output_truncated")),
        "termination": payload.get("termination"),
        "stdout_preview": stdout_text[:1024],
        "stderr_preview": stderr_text[:1024],
        "files": payload.get("files") if isinstance(payload.get("files"), dict) else {},
        "classification": classification,
    }


def exit_for_classification(classification: dict[str, Any], payload: dict[str, Any] | None = None) -> int:
    outcome = classification.get("outcome")
    if outcome == "success":
        return EXIT_OK
    if outcome in ("worker_failure", "worker_timeout", "truncated"):
        return EXIT_FAILED
    if payload is not None and payload.get("status") == "error":
        term = payload.get("termination")
        code = payload.get("exit_code")
        if term != "unknown" and isinstance(code, int) and not isinstance(code, bool):
            return EXIT_FAILED
    if outcome == "unknown_status":
        return EXIT_UNKNOWN
    return EXIT_FAILED


def build_receipt_from_payload(
    *,
    command: str,
    target: str,
    op_id: str | None,
    job_id: str,
    payload: dict[str, Any],
    resumed: bool = False,
) -> tuple[dict[str, Any], int]:
    classification = bridge_wait.classify_result(payload)
    exit_code = exit_for_classification(classification, payload)
    lan_status = bridge_wait.status_from_result(payload)
    worker_res = format_worker_result(payload, classification, job_id)
    next_cands: list[dict[str, Any]] = []
    if exit_code != EXIT_OK:
        ref = f"--op-id {op_id}" if op_id else f"--job-id {job_id}"
        next_cands.append(
            {
                "kind": "status",
                "command": f"t-lan status --target {target} {ref}",
                "reason": classification.get("action") or "Inspect verified failure before any retry",
                "args": {"target": target, "op_id": op_id, "job_id": job_id},
            }
        )
    receipt = {
        "schema": SCHEMA_VERSION,
        "ok": exit_code == EXIT_OK,
        "exit_code": exit_code,
        "command": command,
        "target": target,
        "op_id": op_id,
        "job_id": job_id,
        "resumed": resumed,
        "mac_verified": True,
        "lan_job_status": lan_status,
        "result": worker_res,
        "next_actions": build_next_actions(next_cands),
    }
    return receipt, exit_code


def unknown_timeout_error(
    *,
    target: str,
    op_id: str,
    job_id: str,
    status_obj: dict[str, Any],
    store: StateStore,
    message: str,
) -> TLanError:
    outcome = status_obj.get("outcome") or bridge_wait.UNKNOWN
    store.upsert_operation(op_id, {"status": outcome, "job_id": job_id, "lan_job_status": status_obj})
    if outcome == bridge_wait.REFUSED:
        return TLanError(
            "bridge_job_refused",
            f"Queue envelope for job {job_id} on target {target!r} failed MAC verification",
            exit_code=EXIT_REFUSED,
            hint="Ask the queue owner to inspect queue integrity; never trust tampered files or resubmit",
            details={"target": target, "op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
        )
    return TLanError(
        "bridge_wait_timeout",
        f"{message} (outcome={outcome}); do NOT blindly resubmit",
        exit_code=EXIT_UNKNOWN,
        hint=f"Inspect original operation first via `t-lan status --target {target} --op-id {op_id}` or `t-lan recover --target {target} --op-id {op_id}`",
        details={"target": target, "op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
        next_actions=build_next_actions(
            [
                {"kind": "status", "command": f"t-lan status --target {target} --op-id {op_id}", "reason": "Inspect original job status without resubmitting", "args": {"target": target, "op_id": op_id, "job_id": job_id}},
                {"kind": "wait", "command": f"t-lan wait --target {target} --op-id {op_id}", "reason": "Continue waiting on the SAME job_id", "args": {"target": target, "op_id": op_id, "job_id": job_id}},
                {"kind": "recover", "command": f"t-lan recover --target {target} --op-id {op_id} --plan", "reason": "Plan evidence-gated crash/stuck recovery for the original job_id", "args": {"target": target, "op_id": op_id, "job_id": job_id}},
            ]
        ),
    )


def check_cross_target_op(store: StateStore, op_id: str) -> None:
    other = find_op_other_targets(store.root_dir, store.target, op_id)
    if other:
        raise TLanError(
            "target_mismatch",
            f"--op-id {op_id} is bound to target {other[0]!r}, refusing cross-target access from {store.target!r}",
            exit_code=EXIT_INVALID,
            hint=f"Pass `--target {other[0]}` or use a new --op-id scoped to {store.target!r}",
            details={"requested_target": store.target, "bound_targets": other, "op_id": op_id},
        )


def inspect_status(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
    job_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Non-blocking status check for --op-id and/or --job-id constrained to cfg['target']."""
    target = cfg["target"]
    rec: dict[str, Any] | None = None
    if op_id:
        check_cross_target_op(store, op_id)
        rec = store.get_operation(op_id)
        if rec is None:
            raise TLanError("op_not_found", f"No operation {op_id!r} in target {target!r}", exit_code=EXIT_INVALID)
        if job_id and not rec.get("job_id"):
            raise TLanError("job_op_mismatch", f"--op-id {op_id} has no bound job", exit_code=EXIT_INVALID)
        if rec and rec.get("job_id"):
            rec_jid = str(rec["job_id"])
            if job_id and validate_job_id(job_id) != rec_jid:
                raise TLanError("job_op_mismatch", f"--job-id {job_id} does not match --op-id {op_id} bound job {rec_jid}", exit_code=EXIT_INVALID)
            job_id = rec_jid

    clean_job_id = validate_job_id(job_id) if job_id else None
    lan_status: dict[str, Any] | None = None
    verified_payload: dict[str, Any] | None = None
    if clean_job_id:
        key = load_target_key(cfg)
        lan_status = bridge_wait.job_status(str(cfg["queue_dir"]), key, clean_job_id)
        if lan_status.get("outcome") == bridge_wait.FINISHED:
            verified_payload = bridge_wait.peek_result(str(cfg["queue_dir"]), key, clean_job_id)

    outcome = lan_status.get("outcome") if lan_status else (rec or {}).get("status")
    exit_code = EXIT_UNKNOWN
    ok = False
    if outcome == bridge_wait.REFUSED:
        ok = False
        exit_code = EXIT_REFUSED
    elif verified_payload is not None:
        info = bridge_wait.classify_result(verified_payload)
        exit_code = exit_for_classification(info, verified_payload)
        ok = exit_code == EXIT_OK
        if op_id:
            store.upsert_operation(
                op_id,
                {"status": "completed" if ok else "failed", "exit_code": exit_code, "job_id": clean_job_id, "lan_job_status": lan_status, "raw_result": verified_payload},
            )

    actions: list[dict[str, Any]] = []
    if not ok and clean_job_id and outcome in (bridge_wait.WAITING, bridge_wait.UNKNOWN):
        ref = f"--op-id {op_id}" if op_id else f"--job-id {clean_job_id}"
        actions.append({"kind": "wait", "command": f"t-lan wait --target {target} {ref}", "reason": "Wait for original job result", "args": {"target": target, "job_id": clean_job_id}})
        actions.append({"kind": "recover", "command": f"t-lan recover --target {target} {ref} --plan", "reason": "Inspect/recover stuck original job", "args": {"target": target, "job_id": clean_job_id}})

    compact_rec = None
    if rec:
        compact_rec = {k: rec[k] for k in ("op_id", "command", "target", "status", "exit_code", "job_id", "created_at", "updated_at", "terminal_outcome", "reconciled") if k in rec}

    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": ok,
            "exit_code": exit_code,
            "command": "status",
            "target": target,
            "op_id": op_id,
            "job_id": clean_job_id,
            **queue_metrics_fields(str(cfg["queue_dir"])),
            "mac_verified": bool(verified_payload is not None),
            "operation": compact_rec,
            "lan_job_status": lan_status,
            "result": format_worker_result(verified_payload, bridge_wait.classify_result(verified_payload), clean_job_id) if (verified_payload and clean_job_id) else None,
            "next_actions": build_next_actions(actions),
        },
        exit_code,
    )


def wait_existing_job(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
    job_id: str | None = None,
    plan: bool = False,
) -> tuple[dict[str, Any], int]:
    """Wait across bounded windows for an existing --op-id / --job-id; never resubmits."""
    target = cfg["target"]
    resolved_op_id = op_id
    resolved_job_id = validate_job_id(job_id) if job_id else None
    if resolved_op_id:
        check_cross_target_op(store, resolved_op_id)
        rec = store.get_operation(resolved_op_id)
        if rec is None:
            raise TLanError("op_not_found", f"No operation {resolved_op_id!r} in target {target!r}", exit_code=EXIT_INVALID)
        if resolved_job_id and not rec.get("job_id"):
            raise TLanError("job_op_mismatch", f"--op-id {resolved_op_id} has no bound job", exit_code=EXIT_INVALID)
        if rec.get("job_id"):
            rec_jid = str(rec["job_id"])
            if resolved_job_id and resolved_job_id != rec_jid:
                raise TLanError("job_op_mismatch", f"--job-id {resolved_job_id} mismatches --op-id job {rec_jid}", exit_code=EXIT_INVALID)
            resolved_job_id = rec_jid
    if not resolved_job_id:
        raise TLanError("job_id_required", "Provide --job-id or an --op-id that holds a submitted job_id", exit_code=EXIT_INVALID)

    if plan:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "wait",
                "target": target,
                "op_id": resolved_op_id,
                "job_id": resolved_job_id,
                "resubmit": False,
                "wait_seconds": cfg["wait"],
                "poll_seconds": cfg["poll"],
                "next_actions": [],
            },
            EXIT_OK,
        )

    key = load_target_key(cfg)
    try:
        payload, report = bridge_wait.wait_many_windows(
            str(cfg["queue_dir"]),
            key,
            resolved_job_id,
            total_timeout=float(cfg["wait"]),
            window_timeout=min(float(cfg["wait"]), 60.0),
            poll_seconds=float(cfg["poll"]),
        )
    except bridge.ProtocolError:
        payload = None
        report = {"status": {
            "schema": bridge_wait.STATUS_SCHEMA,
            "jobId": resolved_job_id,
            "outcome": bridge_wait.REFUSED,
        }}
    if payload is not None:
        receipt, exit_code = build_receipt_from_payload(
            command="wait",
            target=target,
            op_id=resolved_op_id,
            job_id=resolved_job_id,
            payload=payload,
            resumed=True,
        )
        receipt["wait_report"] = report
        if resolved_op_id:
            store.upsert_operation(
                resolved_op_id,
                {"status": "completed" if exit_code == EXIT_OK else "failed", "exit_code": exit_code, "lan_job_status": receipt["lan_job_status"], "raw_result": payload},
            )
        return receipt, exit_code

    status_obj = report.get("status") or bridge_wait.job_status(str(cfg["queue_dir"]), key, resolved_job_id)
    if resolved_op_id:
        raise unknown_timeout_error(
            target=target,
            op_id=resolved_op_id,
            job_id=resolved_job_id,
            status_obj=status_obj,
            store=store,
            message=report.get("detail") or f"Still {report.get('outcome')} after wait",
        )
    outcome = status_obj.get("outcome")
    exit_code = EXIT_REFUSED if outcome == bridge_wait.REFUSED else EXIT_UNKNOWN
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": False,
            "exit_code": exit_code,
            "command": "wait",
            "target": target,
            "job_id": resolved_job_id,
            "resubmit_performed": False,
            "lan_job_status": status_obj,
            "wait_report": report,
            "next_actions": build_next_actions(
                [{"kind": "recover", "command": f"t-lan recover --target {target} --job-id {resolved_job_id} --plan", "reason": "Plan recovery for original job", "args": {"target": target, "job_id": resolved_job_id}}]
            ),
        },
        exit_code,
    )
