"""Classify readback while a signed mutation may still be running."""

from typing import Any

from .models import build_next_actions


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
