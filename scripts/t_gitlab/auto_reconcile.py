"""Read-only reconciliation for interrupted Lenovo-local auto-merge operations.

Auto-merge control runs only on Lenovo through ``auto_runtime.control``, and an
interrupted control outcome cannot be proven later: there is no queue receipt
and no GitLab state to read back. Recovery therefore never reissues a control
call, never infers the original outcome from the current runtime state, and
returns a typed unknown with a safe, actionable diagnostic instead of resume
advice, because a later resume can never prove the original outcome.
"""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .models import EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION

OBSERVE_ONLY_ACTIONS = frozenset({"status", "list", "history"})


def _saved_exit_code(record: dict[str, Any]) -> int:
    for value in (record.get("exit_code"), (record.get("result_summary") or {}).get("exit_code")):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return EXIT_UNKNOWN


def _target_of(record: dict[str, Any]) -> str:
    params = record.get("params")
    if isinstance(params, dict):
        return str(params.get("host") or params.get("url") or "")
    return ""


def _unknown_outcome(
    record: dict[str, Any],
    op_id: str | None,
    action: str,
    *,
    mutating: bool,
) -> tuple[dict[str, Any], int]:
    """Typed unknown for an unprovable auto-merge control outcome."""
    if mutating:
        code = "auto_merge_outcome_unknown"
        message = (
            f"Interrupted auto-merge {action} outcome is unprovable with read-only "
            "recovery; the Lenovo runtime owns idempotent state recovery"
        )
        hint = (
            "Run `t-gitlab auto-merge status` (read-only) to observe the current runtime "
            f"state; repeat `t-gitlab auto-merge {action}` with a fresh --op-id only if "
            "the desired state is not already in place. Do not reuse this --op-id for a "
            "duplicate control call."
        )
        exit_code = EXIT_UNKNOWN_MUTATION
    else:
        code = "auto_merge_read_unconfirmed"
        message = (
            f"Interrupted read-only auto-merge {action} result was not captured; "
            "no durable state could have changed"
        )
        hint = (
            f"Repeat `t-gitlab auto-merge {action}` with a fresh --op-id to observe "
            "the current runtime state"
        )
        exit_code = EXIT_UNKNOWN
    details = {
        "action": action,
        "saved_status": record.get("status"),
        "original_error_code": record.get("error_code"),
        "original_could_run": bool(record.get("original_could_run")),
    }
    payload = {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "op_id": op_id,
        "command": "auto-merge",
        "action": action,
        "target": _target_of(record),
        "error": {"code": code, "message": message, "hint": hint, "details": details},
        "next_actions": [],
    }
    return payload, exit_code


def reconcile_auto_merge(
    record: dict[str, Any],
    *,
    op_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Reconcile one interrupted Lenovo-local auto-merge operation without reissues.

    Deterministic terminal outcomes saved at execution time are echoed verbatim;
    no control call is made. Unknown or in-progress outcomes return a typed
    unknown with a safe diagnostic and no resume advice.
    """
    params = record.get("params")
    action = str(params.get("action") or "") if isinstance(params, dict) else ""
    status = record.get("status")
    saved = record.get("result")
    if status in ("blocked", "failed") and isinstance(saved, dict):
        return {**saved, "resumed": True}, _saved_exit_code(record)
    mutating = action not in OBSERVE_ONLY_ACTIONS
    return _unknown_outcome(record, op_id, action, mutating=mutating)
