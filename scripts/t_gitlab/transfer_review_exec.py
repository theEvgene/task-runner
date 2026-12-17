"""Local execution and op-id recovery for the transfer-review command."""

from __future__ import annotations

from typing import Any

from .models import EXIT_INVALID, EXIT_OK, TGitlabError
from .state import StateStore, compute_op_request_digest, operation_matches_request


def execute_transfer_review(
    command: str,
    params: dict[str, Any],
    client: Any,
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    from .transfer_review import run_transfer_review
    from .transfer_review_evidence import verify_transfer_input

    plan_only = bool(params.get("plan"))
    verify_transfer_input(params)
    if plan_only:
        return run_transfer_review(client, params, plan_only=True)
    digest = compute_op_request_digest(command, params)
    with store.operation_lock(op_id):
        existing = store.get_operation(op_id)
        existing_pre: dict[str, Any] = {}
        preserved_destination: str | None = None
        if existing:
            if not operation_matches_request(existing, command, params):
                raise TGitlabError(
                    "op_id_request_mismatch",
                    f"--op-id {op_id} is already bound to a different request payload",
                    exit_code=EXIT_INVALID,
                    hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                )
            if existing.get("status") == "completed" and isinstance(existing.get("result"), dict):
                return existing["result"], EXIT_OK
            raw_pre = existing.get("pre_write")
            if isinstance(raw_pre, dict):
                existing_pre = raw_pre
            frozen_dest = existing_pre.get("destination")
            if isinstance(frozen_dest, dict):
                frozen_dest = frozen_dest.get("mr_url")
            for candidate in (frozen_dest, existing_pre.get("mr_url"), existing.get("mr_url"), params.get("url")):
                if isinstance(candidate, str) and candidate.strip():
                    preserved_destination = candidate
                    break
        else:
            preserved_destination = params.get("url")
        initial_update: dict[str, Any] = {
            "command": command, "mode": mode, "params": params, "request_digest": digest,
            "status": "in_progress",
        }
        if not existing:
            initial_update["mr_url"] = preserved_destination
            initial_update["pre_write"] = {}
        elif not existing.get("mr_url") and preserved_destination:
            initial_update["mr_url"] = preserved_destination
        store.upsert_operation(op_id, initial_update)

        def _prepared(snapshot: dict[str, Any]) -> None:
            # Preserve any frozen pre-write rows/destination across interrupted retries.
            if existing_pre:
                destination = preserved_destination or snapshot.get("destination") or params.get("url")
                if destination:
                    store.upsert_operation(op_id, {"mr_url": destination})
                return
            destination = snapshot.get("destination") or snapshot.get("mr_url") or preserved_destination or params.get("url")
            store.upsert_operation(op_id, {"pre_write": snapshot, "mr_url": destination})

        result, code = run_transfer_review(client, params, plan_only=False, on_prepared=_prepared)
        store.upsert_operation(op_id, {
            "command": command,
            "mode": mode,
            "params": params,
            "request_digest": digest,
            "mr_url": preserved_destination or result.get("mr_url") or params.get("url"),
            "status": "completed" if code == EXIT_OK else "unknown",
            "result": result,
        })
        return result, code
