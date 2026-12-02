"""Classify readback while a signed mutation may still be running."""

from typing import Any

from .models import EXIT_BLOCKED, EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError, build_next_actions, parse_mr_url
from .state import completed_result


def normalize_fetched_reply(record: dict[str, Any], receipt: dict[str, Any], code: int) -> tuple[dict[str, Any], int]:
    if record.get("command") != "reply":
        return receipt, code
    if code != EXIT_OK:
        params = record.get("params") or {}
        try:
            mismatch = any(key in receipt and receipt[key] != expected for key, expected in (
                ("op_id", record.get("op_id")), ("command", "reply"),
                ("discussion_id", params.get("discussion_id")),
            ))
            if "mr_url" in receipt:
                mismatch |= parse_mr_url(receipt["mr_url"])["url"] != parse_mr_url(params.get("url"))["url"]
            if "note_url" in receipt or "note_id" in receipt:
                mismatch = True
        except (TGitlabError, TypeError):
            mismatch = True
        if mismatch:
            exc = TGitlabError("reply_identity_unconfirmed", "Reply receipt identity is unconfirmed", exit_code=EXIT_UNKNOWN_MUTATION)
            return {**exc.to_dict(), "command": "reply", "op_id": record.get("op_id")}, exc.exit_code
        return receipt, code
    try:
        return completed_result({**record, "result": receipt}), code
    except TGitlabError as exc:
        return {**exc.to_dict(), "command": "reply", "op_id": record.get("op_id")}, exc.exit_code


def mask_in_flight_unknown(op_id: str, cmd: str, receipt: dict[str, Any]) -> dict[str, Any]:
    """Keep readback absence unknown whenever an original operation could still run or land."""
    return {
        **receipt,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "status": "unknown",
        "original_could_run": True,
        "error": {
            "code": "mutation_outcome_unknown",
            "message": f"Readback has not observed {cmd}, and an in-flight original operation could still run or land",
            "hint": f"Run `t-gitlab resume --op-id {op_id}` again before retrying; do NOT submit a duplicate write",
        },
        "next_actions": build_next_actions(
            [
                {
                    "kind": "resume",
                    "command": f"t-gitlab resume --op-id {op_id}",
                    "reason": "Re-check queue/GitLab readback without submitting a duplicate mutation",
                    "args": {"op_id": op_id},
                }
            ]
        ),
    }


def terminal_failure(existing: dict, clean_op_id: str, is_mutation: bool) -> TGitlabError:
    term = existing.get("terminal_outcome") or existing.get("error_code") or "failed"
    next_acts = (
        [
            {
                "kind": "resume",
                "command": f"t-gitlab resume --op-id {clean_op_id}",
                "reason": "Reconcile via GitLab readback without resubmitting",
                "args": {"op_id": clean_op_id},
            }
        ]
        if is_mutation
        else []
    )
    return TGitlabError(
        "op_id_terminal_failure",
        f"--op-id {clean_op_id} reached terminal state ({term}); do not silently reuse dead job_id",
        exit_code=EXIT_UNKNOWN_MUTATION if is_mutation else EXIT_BLOCKED,
        hint=(
            f"Run `t-gitlab resume --op-id {clean_op_id}` for readback reconciliation or pass a new --op-id"
            if is_mutation
            else "Use a fresh --op-id"
        ),
        next_actions=next_acts,
        details={"op_id": clean_op_id, "job_id": existing.get("job_id"), "terminal_outcome": term},
    )
