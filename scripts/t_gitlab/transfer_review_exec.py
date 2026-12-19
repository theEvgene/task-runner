"""Local execution and op-id recovery for the transfer-review command."""

from __future__ import annotations

from typing import Any

from .models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError, valid_note_id
from .state import StateStore, compute_op_request_digest, operation_matches_request


def _frozen_destination(frozen: dict[str, Any]) -> str | None:
    dest = frozen.get("destination")
    if isinstance(dest, dict):
        dest = dest.get("mr_url")
    if not isinstance(dest, str) or not dest.strip():
        dest = frozen.get("mr_url")
    return dest.strip() if isinstance(dest, str) and dest.strip() else None


def _normalized_sha(value: Any) -> str | None:
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def _reject_retry_drift(op_id: str, field: str, expected: Any, observed: Any, reason: str) -> None:
    raise TGitlabError(
        "op_id_request_mismatch",
        f"--op-id {op_id} live retry evidence drifted from frozen baseline: {reason}",
        exit_code=EXIT_INVALID,
        hint="Use a fresh --op-id after re-reviewing the live GitHub PR and GitLab MR state",
        details={"op_id": op_id, "field": field, "expected": expected, "observed": observed},
    )


def _approved_rows_match(expected: Any, observed: Any) -> tuple[bool, str | None]:
    from .transfer_review import SEND

    if not isinstance(expected, list) or not expected or not isinstance(observed, list):
        return False, "frozen approved rows are missing, empty, or invalid"
    if len(expected) != len(observed):
        return False, "approved row count changed"
    for index, (frozen_row, current_row) in enumerate(zip(expected, observed)):
        if not isinstance(frozen_row, dict) or not isinstance(current_row, dict):
            return False, f"approved row {index} is malformed"
        for key in ("comment", "body", "path", "new_line"):
            if frozen_row.get(key) != current_row.get(key):
                return False, f"approved row {index} {key} changed"
        frozen_action, current_action = frozen_row.get("action"), current_row.get("action")
        if frozen_action != current_action and not (
            {frozen_action, current_action} <= set(SEND) | {"already_published"}
            and "already_published" in (frozen_action, current_action)
        ):
            return False, f"approved row {index} action changed"
    return True, None


def _validate_frozen_snapshot(
    snapshot: dict[str, Any], frozen: dict[str, Any], op_id: str, *, rows: Any
) -> None:
    frozen_dest = _frozen_destination(frozen)
    current_dest = snapshot.get("destination") or snapshot.get("mr_url")
    if not isinstance(current_dest, str) or not current_dest.strip():
        current_dest = None
    if frozen_dest is None or frozen_dest != current_dest:
        _reject_retry_drift(op_id, "destination", frozen_dest, current_dest, "target MR destination changed")
    frozen_sha = _normalized_sha(frozen.get("expected_sha"))
    current_sha = _normalized_sha(snapshot.get("expected_sha"))
    if frozen_sha is None or frozen_sha != current_sha:
        _reject_retry_drift(op_id, "expected_sha", frozen_sha, current_sha, "approved revision changed")
    matched, reason = _approved_rows_match(frozen.get("approved_rows"), rows)
    if not matched:
        _reject_retry_drift(op_id, "approved_rows", frozen.get("approved_rows"), rows, reason or "approved rows changed")


def _validate_frozen_actor(snapshot: dict[str, Any], frozen: dict[str, Any], op_id: str) -> None:
    frozen_actor, frozen_actor_id = frozen.get("actor"), frozen.get("actor_id")
    expected = {"actor": frozen_actor, "actor_id": frozen_actor_id}
    observed = {"actor": snapshot.get("actor"), "actor_id": snapshot.get("actor_id")}
    if (not isinstance(frozen_actor, str) or not frozen_actor.strip()
            or type(frozen_actor_id) is not int or frozen_actor_id < 1):
        _reject_retry_drift(op_id, "actor", expected, observed, "frozen actor evidence is missing or invalid")
    if frozen_actor != snapshot.get("actor") or frozen_actor_id != snapshot.get("actor_id"):
        _reject_retry_drift(op_id, "actor", expected, observed, "active GitLab actor changed")


def _saved_post_ids(operation: dict[str, Any], op_id: str) -> dict[str, tuple[int | None, str | None]]:
    from .transfer_review_matching import _known_discussion_id

    result = operation.get("result")
    if not isinstance(result, dict):
        return {}
    rows = result.get("rows")
    if rows is None:
        return {}
    fail = lambda: TGitlabError(
        "transfer_review_saved_identity_invalid",
        f"--op-id {op_id} saved review result contains invalid note identity",
        exit_code=EXIT_UNKNOWN_MUTATION,
    )
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise fail()
    saved: dict[str, tuple[int | None, str | None]] = {}
    for item in rows:
        note_id, discussion_id = item.get("note_id"), item.get("discussion_id")
        if note_id is None and discussion_id is None:
            continue  # Lost POST response: only frozen content and actor are available.
        comment_id = item.get("comment")
        if (not isinstance(comment_id, str) or not comment_id or comment_id in saved
                or (note_id is not None and not valid_note_id(note_id))
                or (discussion_id is not None and not _known_discussion_id(discussion_id))):
            raise fail()
        saved[comment_id] = (note_id if valid_note_id(note_id) else None,
                             discussion_id if _known_discussion_id(discussion_id) else None)
    return saved


def _snapshot_approved_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    from .transfer_review import SEND
    from .transfer_review_rules import classify_response, desired_body_for

    rows: list[dict[str, Any]] = []
    for comment in snapshot.get("comments") or []:
        action = classify_response(comment.get("response"))
        if action in SEND:
            rows.append({
                "comment": comment["id"], "action": action,
                "body": desired_body_for(comment, action),
                "path": comment["path"], "new_line": comment["new_line"],
            })
    return rows


def execute_transfer_review(
    command: str,
    params: dict[str, Any],
    client: Any,
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    from . import cli_exec
    from .transfer_review import run_transfer_review
    from .transfer_review_evidence import verify_transfer_input
    from .transfer_review_input import load_review_input

    plan_only = bool(params.get("plan"))
    verify_transfer_input(params)
    if plan_only:
        return run_transfer_review(client, params, plan_only=True)
    snapshot = load_review_input(params)
    with cli_exec.mr_lock(snapshot["mr_url"], manual=True) as locked:
        if not locked:
            raise TGitlabError(
                "mr_lock_unavailable",
                f"Could not acquire the manual MR lock for {snapshot['mr_url']}",
                exit_code=EXIT_BLOCKED,
            )
        return _execute_locked(command, params, client, store, op_id, mode, snapshot)


def _execute_locked(
    command: str,
    params: dict[str, Any],
    client: Any,
    store: StateStore,
    op_id: str,
    mode: str,
    snapshot: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    from .transfer_review import run_transfer_review
    from .transfer_review_retry import pin_transfer_params

    params = pin_transfer_params(params, snapshot)
    digest = compute_op_request_digest(command, params)
    with store.operation_lock(op_id):
        existing = store.get_operation(op_id)
        existing_pre: dict[str, Any] = {}
        preserved_destination: str | None = None
        saved_post_ids: dict[str, tuple[int | None, str | None]] = {}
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
            saved_post_ids = _saved_post_ids(existing, op_id)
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

        if existing_pre:
            _validate_frozen_snapshot(
                snapshot, existing_pre, op_id, rows=_snapshot_approved_rows(snapshot)
            )
        else:
            store.upsert_operation(op_id, initial_update)

        def _prepared(prepared_snapshot: dict[str, Any], *, send_rows: bool = True) -> None:
            # Validate frozen evidence before any retry POST, no-op success, or record change.
            if existing_pre:
                _validate_frozen_snapshot(prepared_snapshot, existing_pre, op_id, rows=prepared_snapshot.get("approved_rows"))
                _validate_frozen_actor(prepared_snapshot, existing_pre, op_id)
                destination = preserved_destination or prepared_snapshot.get("destination") or prepared_snapshot.get("mr_url") or params.get("url")
                update = dict(initial_update)
                if destination:
                    update["mr_url"] = destination
                store.upsert_operation(op_id, update)
                return
            if not send_rows:
                return
            destination = prepared_snapshot.get("destination") or prepared_snapshot.get("mr_url") or preserved_destination or params.get("url")
            store.upsert_operation(op_id, {"pre_write": prepared_snapshot, "mr_url": destination})

        result, code = run_transfer_review(
            client, params, plan_only=False, on_prepared=_prepared, snapshot=snapshot,
            saved_post_ids=saved_post_ids, op_id=op_id,
        )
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
