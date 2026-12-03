"""Core domain models, validators, centralized errors, and secret redaction."""

from __future__ import annotations

import re
from typing import Any

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_UNKNOWN = 3
EXIT_CONFLICT = 4
EXIT_REFUSED = 5

OP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
STEP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:glpat|glrt|gldt|glsa|gloas)-[A-Za-z0-9_.-]{6,}"),
    re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,})"),
    re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(PRIVATE-TOKEN|Authorization)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(
        r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|session[_-]?cookie|hmac[_-]?key)\s*[:=]\s*[^\s,;\"']+"
    ),
)


def redact_secrets(text: str) -> str:
    """Mask token-like or credential substrings before storing or printing."""
    if not text:
        return ""
    result = str(text)
    result = _SECRET_PATTERNS[0].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[1].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[2].sub(r"\1 <redacted>", result)
    result = _SECRET_PATTERNS[3].sub(r"\1: <redacted>", result)
    result = _SECRET_PATTERNS[4].sub(r"\1=<redacted>", result)
    return result


def build_next_actions(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep at most one suggested action per kind."""
    seen: set[str] = set()
    actions: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        if not kind or kind in seen:
            continue
        seen.add(kind)
        actions.append(
            {
                "kind": kind,
                "command": str(item.get("command") or ""),
                "reason": str(item.get("reason") or ""),
                "args": dict(item.get("args") or {}),
            }
        )
    return actions


class TLanError(Exception):
    """Structured fail-closed error with recovery guidance."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_INVALID,
        hint: str | None = None,
        next_actions: list[dict[str, Any]] | None = None,
        details: dict[str, Any] | None = None,
        log_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.log_reason = log_reason
        self.message = redact_secrets(message)
        self.exit_code = int(exit_code)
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


def validate_op_id(op_id: str) -> str:
    cleaned = (op_id or "").strip()
    if not OP_ID_RE.fullmatch(cleaned):
        raise TLanError(
            "invalid_op_id",
            "--op-id must match ^[A-Za-z0-9._-]{4,64}$",
            exit_code=EXIT_INVALID,
        )
    return cleaned


def validate_job_id(job_id: str) -> str:
    cleaned = (job_id or "").strip().lower()
    if not JOB_ID_RE.fullmatch(cleaned):
        raise TLanError(
            "invalid_job_id",
            "--job-id must be 32 lowercase hex characters",
            exit_code=EXIT_INVALID,
        )
    return cleaned


def validate_target_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not TARGET_NAME_RE.fullmatch(cleaned) or cleaned in (".", ".."):
        raise TLanError(
            "invalid_target",
            f"Target name must match ^[A-Za-z0-9._-]{{1,48}}$ (got {name!r})",
            exit_code=EXIT_INVALID,
        )
    return cleaned


def validate_step_id(step_id: str) -> str:
    cleaned = (step_id or "").strip()
    if not STEP_ID_RE.fullmatch(cleaned) or cleaned in (".", ".."):
        raise TLanError(
            "invalid_step_id",
            f"Step id must match ^[A-Za-z0-9._-]{{1,48}}$ (got {step_id!r})",
            exit_code=EXIT_INVALID,
        )
    return cleaned
