"""Shared readback outcomes for interrupted mutations."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .models import EXIT_UNKNOWN_MUTATION


def _unknown_reconcile(
    op_id: str | None,
    cmd: str,
    target: str,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "op_id": op_id,
        "command": cmd,
        "target": target,
        "error": {"code": code, "message": message, "details": details or {}},
        "next_actions": [],
    }, EXIT_UNKNOWN_MUTATION


def _not_observed(op_id: str | None, cmd: str, target: str) -> tuple[dict[str, Any], int]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": False,
        "op_id": op_id,
        "command": cmd,
        "target": target,
        "error": {
            "code": "mutation_not_observed",
            "message": f"Readback confirms {cmd} has not landed on GitLab",
            "hint": f"Safe to invoke a fresh {cmd} with a new --op-id",
        },
        "next_actions": [],
    }, EXIT_UNKNOWN_MUTATION
