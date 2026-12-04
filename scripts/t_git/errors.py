"""Centralized t-git errors, exit codes, and stable next-action shapes."""

from __future__ import annotations

from typing import Any

from t_gitlab.models import build_next_actions, redact_secrets

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_INVALID = 2
EXIT_UNKNOWN = 3
EXIT_CONFLICT = 4
EXIT_INCOMPLETE = 6

__all__ = [
    "EXIT_OK",
    "EXIT_BLOCKED",
    "EXIT_INVALID",
    "EXIT_UNKNOWN",
    "EXIT_CONFLICT",
    "EXIT_INCOMPLETE",
    "TGitError",
    "build_next_actions",
    "next_action",
]


def next_action(kind: str, command: str, reason: str, **args: Any) -> dict[str, Any]:
    """One actionable, non-secret follow-up command."""
    return {"kind": kind, "command": command, "reason": reason, "args": dict(args)}


class TGitError(Exception):
    """A fail-closed t-git refusal with a stable code and recovery hint."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_INVALID,
        hint: str | None = None,
        next_actions: list[dict[str, Any]] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = redact_secrets(message)
        self.exit_code = exit_code
        self.hint = redact_secrets(hint) if hint else None
        self.next_actions = build_next_actions(next_actions or [])
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "exit_code": self.exit_code,
            "error": {
                "code": self.code,
                "message": self.message,
                "hint": self.hint,
                "details": self.details,
            },
            "next_actions": self.next_actions,
        }
