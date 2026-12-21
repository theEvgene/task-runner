"""Read-only reconciliation over the signed LAN bridge for t-gitlab."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import shell_command as shell_cmd  # noqa: E402
from .bridge_finalize import finalize_reconcile_result
from .bridge_route import check_operation_route
from .bridge_stage import (
    MUTATING_COMMANDS,
    _cleanup_staged_files,
    _load_key_checked,
    _stage_text_file,
    bridge,
    bridge_wait,
    build_lenovo_argv,
)
from .models import EXIT_INVALID, EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION, TGitlabError
from .state import StateStore


def fetch_pending_reconcile_job(
    *,
    rec_job_id: str,
    op_record: dict[str, Any],
    cfg: dict[str, Any],
    store: StateStore,
    key: bytes | None = None,
    original_could_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Poll/fetch an already submitted read-only reconcile job without creating a duplicate job."""
    check_operation_route(store.get_operation(op_record["op_id"]) or op_record, cfg)
    loaded_key = key or _load_key_checked(cfg)
    op_id, cmd = str(op_record.get("op_id") or ""), str(op_record.get("command") or "")
    staged = list(op_record.get("reconcile_staged_files") or [])
    could_run = bool(original_could_run or op_record.get("original_could_run") or (op_record.get("mode") == "bridge" and op_record.get("status") in ("submitting", "submitted", "unknown") and not op_record.get("job_id")))
    try:
        payload = bridge.fetch_result(str(cfg["queue_dir"]), loaded_key, rec_job_id, timeout_seconds=float(cfg["wait"]), poll_seconds=float(cfg["poll"]))
    except bridge.FetchTimeout as exc:
        status_obj = bridge_wait.job_status(str(cfg["queue_dir"]), loaded_key, rec_job_id)
        if status_obj.get("outcome") == bridge_wait.FINISHED:
            peeked = bridge_wait.peek_result(str(cfg["queue_dir"]), loaded_key, rec_job_id)
            if peeked is not None:
                return finalize_reconcile_result(payload=peeked, rec_job_id=rec_job_id, op_id=op_id, cmd=cmd, could_run=could_run, staged=staged, store=store)
        elif status_obj.get("outcome") == bridge_wait.REFUSED:
            _cleanup_staged_files(staged)
            store.upsert_operation(op_id, {"reconcile_job_id": None, "reconcile_staged_files": [], "lan_reconcile_status": status_obj})
            raise TGitlabError("bridge_job_refused", f"Signed queue entry for reconcile job {rec_job_id} failed verification on fetch", exit_code=EXIT_INVALID, details={"op_id": op_id, "reconcile_job_id": rec_job_id, "lan_job_status": status_obj}) from exc
        store.upsert_operation(op_id, {"status": "unknown", "reconcile_job_id": rec_job_id, "lan_reconcile_status": status_obj, "last_error": str(exc)})
        raise TGitlabError("bridge_reconcile_timeout", f"Timed out waiting for read-only reconcile job {rec_job_id} for op_id={op_id}", exit_code=EXIT_UNKNOWN, hint=f"Run `t-gitlab resume --op-id {op_id}` to fetch the pending reconcile job without duplicate writes", details={"op_id": op_id, "reconcile_job_id": rec_job_id, "lan_job_status": status_obj}) from exc
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as exc:
        store.upsert_operation(op_id, {"reconcile_job_id": rec_job_id, "last_error": str(exc)})
        raise TGitlabError("bridge_reconcile_failed", f"Failed fetching reconcile job {rec_job_id}: {exc}", exit_code=EXIT_UNKNOWN_MUTATION, details={"op_id": op_id, "reconcile_job_id": rec_job_id}) from exc
    return finalize_reconcile_result(payload=payload, rec_job_id=rec_job_id, op_id=op_id, cmd=cmd, could_run=could_run, staged=staged, store=store)


def reconcile_via_bridge(
    *,
    op_record: dict[str, Any],
    cfg: dict[str, Any],
    store: StateStore,
    original_could_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Dispatch a read-only Lenovo reconciliation job over the signed queue when worker died or timed out."""
    op_id, cmd = str(op_record.get("op_id") or ""), str(op_record.get("command") or "")
    if cmd not in MUTATING_COMMANDS:
        raise TGitlabError("reconcile_unsupported", f"Command {cmd!r} is not a reconcilable mutation", exit_code=EXIT_UNKNOWN_MUTATION)
    could_run = bool(original_could_run or op_record.get("original_could_run") or (op_record.get("mode") == "bridge" and op_record.get("status") in ("submitting", "submitted", "unknown") and not op_record.get("job_id")))
    check_operation_route(store.get_operation(op_id) or op_record, cfg)
    key = _load_key_checked(cfg)
    snapshot = {"op_id": op_id, "command": cmd, "params": op_record.get("params") or {}, "pre_write": op_record.get("pre_write") or {}}
    snap_json = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    staged_paths: list[Path] = []
    rec_params: dict[str, Any] = {"op_id": op_id}
    if cfg.get("shared_dell_dir") and cfg.get("shared_lenovo_dir"):
        dell_txt, lenovo_txt = _stage_text_file(content=snap_json, prefix="reconcile", cfg=cfg, op_id=op_id)
        staged_paths.append(dell_txt)
        rec_params["reconcile_file"] = lenovo_txt
    else:
        rec_params["reconcile_b64"] = base64.urlsafe_b64encode(snap_json.encode("utf-8")).decode("ascii")

    argv, receipt_script = build_lenovo_argv("resume", rec_params, cfg, op_id)
    try:
        ps_cmd = shell_cmd.build_for_transport(argv, "powershell")
    except shell_cmd.ShellDialectError as exc:
        _cleanup_staged_files(staged_paths)
        raise TGitlabError("bridge_command_unsafe", f"Reconcile command failed syntax gate: {exc}", exit_code=EXIT_UNKNOWN_MUTATION) from exc
    try:
        rec_job_id = bridge.submit_job(str(cfg["queue_dir"]), key, ps_cmd, str(cfg["lenovo_checkout"]), timeout_seconds=int(cfg["job_timeout"]), max_output_bytes=int(cfg["max_output"]), dialect="powershell", receipt_script_path=receipt_script, expected_working_directory=str(cfg["lenovo_checkout"]))
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, ValueError) as exc:
        _cleanup_staged_files(staged_paths)
        raise TGitlabError("bridge_reconcile_submit_failed", f"Failed submitting read-only reconcile job: {exc}", exit_code=EXIT_UNKNOWN_MUTATION) from exc

    staged_list = [str(p) for p in staged_paths]
    store.upsert_operation(op_id, {"reconcile_job_id": rec_job_id, "reconcile_staged_files": staged_list, "original_could_run": could_run})
    return fetch_pending_reconcile_job(rec_job_id=rec_job_id, op_record={**op_record, "reconcile_staged_files": staged_list, "original_could_run": could_run}, cfg=cfg, store=store, key=key, original_could_run=could_run)
