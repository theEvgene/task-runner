"""Canonical signed LAN bridge submission and result fetching for t-lan."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from ._foundation import bridge, bridge_wait
from .bridge_status import (
    build_receipt_from_payload as _build_receipt_from_payload,
    check_cross_target_op as _check_cross_target_op,
    inspect_status,
    unknown_timeout_error as _unknown_timeout_error,
    wait_existing_job,
)
from .config import load_target_key
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNKNOWN,
    TLanError,
    build_next_actions,
)
from .packing import prepare_short_command
from .state import (
    StateStore,
    compute_request_digest,
    generate_op_id,
    operation_matches_request,
)

__all__ = [
    "_build_receipt_from_payload",
    "_check_cross_target_op",
    "fetch_verified_job",
    "inspect_status",
    "run_short_job",
    "wait_existing_job",
]


def run_short_job(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    params: dict[str, Any],
    op_id: str | None = None,
    plan: bool = False,
    command_label: str = "run",
) -> tuple[dict[str, Any], int]:
    """Prepare on Dell, send to Lenovo via canonical signed bridge, fetch and verify result."""
    clean_op_id = op_id or generate_op_id(command_label)
    target = cfg["target"]
    dialect = params.get("dialect") or "powershell"
    timeout_s = int(cfg["job_timeout"] if params.get("timeout") is None else params["timeout"])
    prepared = prepare_short_command(
        command=params.get("command"),
        argv_json=params.get("argv_json"),
        dialect=dialect,
        timeout_seconds=timeout_s,
        target=target,
    )
    expected_cwd = params.get("expected_cwd") or cfg.get("lenovo_checkout")
    working_dir = params.get("cwd") or expected_cwd or ""
    if not working_dir:
        raise TLanError("config_missing", f"Target {target!r} requires --cwd or configured lenovo_checkout", exit_code=EXIT_INVALID)
    if not expected_cwd:
        expected_cwd = working_dir

    new_job_id = bridge.generate_job_id()
    try:
        payload = bridge.build_job_payload(
            job_id=new_job_id,
            command=prepared["transport_command"],
            working_directory=working_dir,
            timeout_seconds=timeout_s,
            max_output_bytes=int(cfg["max_output"]),
            return_files=list(params.get("return_files") or []),
            dialect=prepared["dialect"],
            expected_working_directory=expected_cwd,
        )
    except (bridge.BridgeError, bridge.ProtocolError, ValueError) as exc:
        raise TLanError("bridge_build_failed", f"Cannot build job payload: {exc}", exit_code=EXIT_INVALID) from exc

    if plan:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": command_label,
                "target": target,
                "op_id": clean_op_id,
                "dialect": prepared["dialect"],
                "transport_command": prepared["transport_command"],
                "working_directory": working_dir,
                "expected_working_directory": expected_cwd,
                "timeout_seconds": timeout_s,
                "max_output_bytes": int(cfg["max_output"]),
                "queue_dir": cfg["queue_dir"],
                "next_actions": [],
            },
            EXIT_OK,
        )

    _check_cross_target_op(store, clean_op_id)
    key = load_target_key(cfg)
    queue_dir = str(cfg["queue_dir"])
    jobs_dir = Path(queue_dir) / "jobs"
    results_dir = Path(queue_dir) / "results"
    if not jobs_dir.is_dir() or not results_dir.is_dir():
        raise TLanError(
            "queue_missing",
            f"Queue directories jobs/results unavailable for target {target!r} at {queue_dir}",
            exit_code=EXIT_INVALID,
            hint="Verify queue mount/directory for this target; nothing was submitted",
        )

    digest_params = {
        "command": prepared["transport_command"],
        "dialect": dialect,
        "cwd": working_dir,
        "expected_cwd": expected_cwd,
        "timeout": timeout_s,
        "max_output": int(cfg["max_output"]),
        "return_files": list(params.get("return_files") or []),
        "claims": list(params.get("claims") or []),
    }
    digest = compute_request_digest(command_label, target, digest_params)

    with store.operation_lock(clean_op_id):
        existing = store.get_operation(clean_op_id)
        existing_job_id: str | None = None
        if existing:
            if not operation_matches_request(existing, command_label, target, digest_params):
                raise TLanError(
                    "op_id_request_mismatch",
                    f"--op-id {clean_op_id} is already bound to a different request/target",
                    exit_code=EXIT_INVALID,
                    hint=f"Inspect via `t-lan status --target {target} --op-id {clean_op_id}` or pick a new --op-id",
                )
            if existing.get("status") == "completed" and isinstance(existing.get("raw_result"), dict) and existing.get("job_id"):
                cached_jid = str(existing["job_id"])
                live_st = bridge_wait.job_status(queue_dir, key, cached_jid)
                if live_st.get("outcome") == bridge_wait.REFUSED:
                    store.upsert_operation(clean_op_id, {"status": "refused", "exit_code": EXIT_REFUSED, "lan_job_status": live_st})
                    raise TLanError(
                        "bridge_result_unverifiable",
                        f"Signed queue envelope verification failed for job {cached_jid}",
                        exit_code=EXIT_REFUSED,
                        details={"target": target, "op_id": clean_op_id, "job_id": cached_jid, "lan_job_status": live_st},
                    )
                try:
                    verified = bridge_wait.peek_result(queue_dir, key, cached_jid) if live_st.get("outcome") == bridge_wait.FINISHED else None
                except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as exc:
                    refused = {"schema": bridge_wait.STATUS_SCHEMA, "jobId": cached_jid, "outcome": bridge_wait.REFUSED}
                    raise _unknown_timeout_error(target=target, op_id=clean_op_id, job_id=cached_jid, status_obj=refused, store=store, message="Live result verification failed") from exc
                if verified is None:
                    raise _unknown_timeout_error(target=target, op_id=clean_op_id, job_id=cached_jid, status_obj=live_st, store=store, message="Original signed result is missing or unavailable")
                return _build_receipt_from_payload(
                    command=command_label,
                    target=target,
                    op_id=clean_op_id,
                    job_id=cached_jid,
                    payload=verified,
                    resumed=True,
                )
            if existing.get("job_id"):
                existing_job_id = str(existing["job_id"])
                claims_dir = Path(queue_dir) / "claims"
                if (
                    (jobs_dir / f"{existing_job_id}.json").is_file()
                    or (results_dir / f"{existing_job_id}.json").is_file()
                    or (claims_dir / f"{existing_job_id}.json").is_file()
                ):
                    job_id = existing_job_id
                elif existing.get("status") == "submitting":
                    raise TLanError(
                        "op_id_unknown_in_flight",
                        f"--op-id {clean_op_id} was interrupted in 'submitting' (job_id={existing_job_id}) and queue envelopes are absent; refusing blind resubmit",
                        exit_code=EXIT_UNKNOWN,
                        hint=f"Inspect queue/share visibility via `t-lan status --target {target} --op-id {clean_op_id}` or `t-lan recover --target {target} --op-id {clean_op_id} --plan`",
                        details={"target": target, "op_id": clean_op_id, "job_id": existing_job_id, "resubmit_performed": False},
                        next_actions=build_next_actions(
                            [
                                {"kind": "status", "command": f"t-lan status --target {target} --op-id {clean_op_id}", "reason": "Check original operation state without resubmitting", "args": {"target": target, "op_id": clean_op_id, "job_id": existing_job_id}},
                                {"kind": "recover", "command": f"t-lan recover --target {target} --op-id {clean_op_id} --plan", "reason": "Check original operation recovery options", "args": {"target": target, "op_id": clean_op_id, "job_id": existing_job_id}},
                            ]
                        ),
                    )
                else:
                    raise TLanError(
                        "unknown_existing_operation",
                        f"--op-id {clean_op_id} has recorded job_id {existing_job_id} whose queue files are absent; check status/recover instead of replaying",
                        exit_code=EXIT_UNKNOWN,
                        details={"target": target, "op_id": clean_op_id, "job_id": existing_job_id, "resubmit_performed": False},
                        next_actions=build_next_actions(
                            [{"kind": "status", "command": f"t-lan status --target {target} --op-id {clean_op_id}", "reason": "Check original operation state", "args": {"target": target, "op_id": clean_op_id}}]
                        ),
                    )
            elif existing.get("status") == "submitting":
                raise TLanError(
                    "op_id_unknown_in_flight",
                    f"--op-id {clean_op_id} is stuck in 'submitting' without a persisted job_id; refusing blind replay",
                    exit_code=EXIT_UNKNOWN,
                    details={"target": target, "op_id": clean_op_id, "job_id": None, "resubmit_performed": False},
                )
        else:
            job_id = new_job_id

        if existing_job_id is None:
            try:
                sealed = bridge.seal(payload, key)
            except (bridge.BridgeError, bridge.ProtocolError, ValueError) as exc:
                raise TLanError("bridge_build_failed", f"Cannot seal job payload: {exc}", exit_code=EXIT_INVALID) from exc

            store.upsert_operation(
                clean_op_id,
                {"command": command_label, "params": digest_params, "request_digest": digest, "job_id": job_id, "status": "submitting"},
            )
            try:
                claims = params.get("claims")
                if claims:
                    from managed_write import publish_reserved

                    publish_reserved(Path(queue_dir), key, bridge, payload, list(claims))
                else:
                    bridge.publish(str(jobs_dir), job_id, sealed)
            except bridge.JobExistsError:
                pass
            except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, ValueError, OSError) as exc:
                if not (jobs_dir / f"{job_id}.json").is_file():
                    store.upsert_operation(clean_op_id, {"status": "submit_failed", "last_error": str(exc)})
                    raise TLanError("bridge_submit_failed", f"Signed queue publish failed: {exc}", exit_code=EXIT_INVALID) from exc

            store.upsert_operation(clean_op_id, {"status": "submitted", "job_id": job_id})

    return fetch_verified_job(cfg=cfg, key=key, store=store, op_id=clean_op_id, job_id=job_id, command_label=command_label, resumed=bool(existing_job_id))


def fetch_verified_job(
    *,
    cfg: dict[str, Any],
    key: bytes,
    store: StateStore,
    op_id: str,
    job_id: str,
    command_label: str = "run",
    resumed: bool = False,
) -> tuple[dict[str, Any], int]:
    """Wait and MAC-verify result for existing job_id without ever resubmitting."""
    target = cfg["target"]
    queue_dir = str(cfg["queue_dir"])
    try:
        payload = bridge.fetch_result(
            queue_dir,
            key,
            job_id,
            timeout_seconds=float(cfg["wait"]),
            poll_seconds=float(cfg["poll"]),
        )
    except bridge.FetchTimeout as exc:
        status_obj = bridge_wait.job_status(queue_dir, key, job_id)
        if status_obj.get("outcome") == bridge_wait.FINISHED:
            peeked = bridge_wait.peek_result(queue_dir, key, job_id)
            if peeked is not None:
                payload = peeked
            else:
                raise _unknown_timeout_error(target=target, op_id=op_id, job_id=job_id, status_obj=status_obj, store=store, message=str(exc)) from exc
        else:
            raise _unknown_timeout_error(target=target, op_id=op_id, job_id=job_id, status_obj=status_obj, store=store, message=str(exc)) from exc
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as exc:
        status_obj = {"schema": bridge_wait.STATUS_SCHEMA, "jobId": job_id, "outcome": bridge_wait.REFUSED}
        store.upsert_operation(op_id, {"status": "refused", "job_id": job_id, "last_error": str(exc)})
        raise TLanError(
            "bridge_result_unverifiable",
            f"Signed queue result verification failed for job {job_id}: {exc}",
            exit_code=EXIT_REFUSED,
            details={"target": target, "op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
        ) from exc

    if payload is None:
        status_obj = bridge_wait.job_status(queue_dir, key, job_id)
        raise _unknown_timeout_error(target=target, op_id=op_id, job_id=job_id, status_obj=status_obj, store=store, message="Live result unavailable")

    receipt, exit_code = _build_receipt_from_payload(
        command=command_label, target=target, op_id=op_id, job_id=job_id, payload=payload, resumed=resumed
    )
    store.upsert_operation(
        op_id,
        {
            "status": "completed" if exit_code == EXIT_OK else "failed",
            "exit_code": exit_code,
            "job_id": job_id,
            "lan_job_status": receipt["lan_job_status"],
            "raw_result": payload,
            "result_summary": receipt["result"]["classification"],
        },
    )
    return receipt, exit_code
