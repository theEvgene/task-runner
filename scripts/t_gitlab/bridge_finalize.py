"""Finalize one reconciled signed result into durable local state."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .bridge_readback import mask_in_flight_unknown, normalize_fetched_reply
from .bridge_route import public_result
from .bridge_stage import _cleanup_staged_files, _parse_receipt_from_payload
from .models import EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError
from .state import StateStore


def finalize_reconcile_result(
    *,
    payload: dict[str, Any],
    rec_job_id: str,
    op_id: str,
    cmd: str,
    could_run: bool,
    staged: list[str] | list[Path],
    store: StateStore,
) -> tuple[dict[str, Any], int]:
    _cleanup_staged_files(staged)
    try:
        receipt, exit_code, _ = _parse_receipt_from_payload(payload, rec_job_id, op_id, preserve_op_id=cmd == "reply")
    except TGitlabError:
        store.upsert_operation(op_id, {"reconcile_job_id": None, "reconcile_staged_files": []})
        raise
    if cmd == "reply":
        receipt, exit_code = normalize_fetched_reply(store.get_operation(op_id) or {"command": cmd, "op_id": op_id}, receipt, exit_code)
        receipt.setdefault("op_id", op_id)
    route = (store.get_operation(op_id) or {}).get("bridge_route") or {}
    receipt = public_result(receipt, {"bridge_target": route.get("target")})
    receipt["resumed"] = True
    receipt["reconcile_job_id"] = rec_job_id
    if exit_code == EXIT_OK:
        store.upsert_operation(op_id, {"status": "completed", "original_could_run": False, "result": receipt, "result_summary": {"ok": receipt.get("ok"), "exit_code": 0}, "reconcile_job_id": None, "reconcile_staged_files": []})
    else:
        if could_run and (receipt.get("applied") is False or
                          (exit_code == EXIT_UNKNOWN_MUTATION and receipt.get("applied") is None)):
            receipt = mask_in_flight_unknown(op_id, cmd, receipt)
            exit_code = EXIT_UNKNOWN_MUTATION
        store.upsert_operation(op_id, {"status": "unknown", "original_could_run": could_run, "error_code": (receipt.get("error") or {}).get("code"), "reconcile_job_id": None, "reconcile_staged_files": []})
    return receipt, exit_code
