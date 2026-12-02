"""Classify readback while a signed mutation may still be running."""

from typing import Any

from .models import EXIT_OK, TGitlabError, build_next_actions
from .state import completed_result


def normalize_fetched_reply(record: dict[str, Any], receipt: dict[str, Any], code: int) -> tuple[dict[str, Any], int]:
    if code != EXIT_OK or record.get("command") != "reply":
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
