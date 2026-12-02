"""Core domain models, URL/SHA validation, centralized errors, and redaction."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlsplit

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_INVALID = 2
EXIT_UNKNOWN = 3
EXIT_CONFLICT = 4
EXIT_UNKNOWN_MUTATION = 5
EXIT_INCOMPLETE = 6

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IID_RE = re.compile(r"^[1-9][0-9]*$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
OP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(?::[0-9]{1,5})?$")
JOB_ID_RE = re.compile(r"^[1-9][0-9]*$")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:glpat|glrt|gldt|glsa|gloas)-[A-Za-z0-9_.-]{6,}"),
    re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,})"),
    re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(PRIVATE-TOKEN|Authorization)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|session[_-]?cookie)\s*[:=]\s*[^\s,;\"']+"),
)


def redact_secrets(text: str) -> str:
    """Mask token-like substrings before storing or printing text."""
    if not text:
        return ""
    result = str(text)
    result = _SECRET_PATTERNS[0].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[1].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[2].sub(r"\1 <redacted>", result)
    result = _SECRET_PATTERNS[3].sub(r"\1: <redacted>", result)
    result = _SECRET_PATTERNS[4].sub(r"\1=<redacted>", result)
    return result


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences and carriage returns from job traces."""
    if not text:
        return ""
    cleaned = ANSI_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


class TGitlabError(Exception):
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
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = redact_secrets(message)
        self.exit_code = exit_code
        self.hint = redact_secrets(hint) if hint else None
        self.next_actions = build_next_actions(next_actions or [])
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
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
        return payload


def parse_mr_url(url: str) -> dict[str, Any]:
    """Parse an https GitLab MR URL into canonical identity fields."""
    if not isinstance(url, str):
        raise TGitlabError("invalid_mr_url", "MR URL must be a string", exit_code=EXIT_INVALID)
    raw = url.strip()
    if not raw:
        raise TGitlabError(
            "invalid_mr_url",
            "MR URL is empty",
            exit_code=EXIT_INVALID,
            hint="Pass --url https://<host>/<group>/<project>/-/merge_requests/<iid>",
        )
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise TGitlabError("invalid_mr_url", f"Malformed URL: {exc}", exit_code=EXIT_INVALID) from exc
    if parts.scheme != "https":
        raise TGitlabError(
            "invalid_mr_url",
            "MR URL must use https",
            exit_code=EXIT_INVALID,
            hint="Use an https:// URL for corporate GitLab",
        )
    if parts.username or parts.password:
        raise TGitlabError(
            "url_credentials_forbidden",
            "URL must not contain embedded credentials",
            exit_code=EXIT_INVALID,
            hint="Remove userinfo from URL; authentication stays on Lenovo via dp glab",
        )
    if not parts.hostname:
        raise TGitlabError("invalid_mr_url", "MR URL has no hostname", exit_code=EXIT_INVALID)
    host = parts.netloc.lower()
    marker = "/-/merge_requests/"
    path = parts.path.rstrip("/")
    head, sep, tail = path.partition(marker)
    if not sep or not head:
        raise TGitlabError(
            "invalid_mr_url",
            "URL must match https://<host>/<group>/<project>/-/merge_requests/<iid>",
            exit_code=EXIT_INVALID,
        )
    project = head.strip("/")
    if not project or "//" in project or ".." in project.split("/") or "." in project.split("/"):
        raise TGitlabError("invalid_mr_url", "Project path in MR URL is invalid", exit_code=EXIT_INVALID)
    iid_part = tail.split("/", 1)[0]
    suffix = tail.split("/", 1)[1] if "/" in tail else ""
    if suffix and suffix not in ("diffs", "pipelines", "commits", "overview"):
        raise TGitlabError("invalid_mr_url", f"Unsupported MR URL suffix: /{suffix}", exit_code=EXIT_INVALID)
    if not IID_RE.fullmatch(iid_part):
        raise TGitlabError("invalid_mr_url", "MR IID must be a positive integer", exit_code=EXIT_INVALID)
    iid = int(iid_part)
    canonical = f"https://{host}/{project}/-/merge_requests/{iid}"
    return {
        "host": host,
        "project": project,
        "project_encoded": quote(project, safe=""),
        "iid": iid,
        "url": canonical,
    }


def validate_host(host: str) -> str:
    cleaned = (host or "").strip().lower()
    if not cleaned or not HOST_RE.fullmatch(cleaned):
        raise TGitlabError(
            "invalid_host",
            f"Invalid GitLab host: {host!r}",
            exit_code=EXIT_INVALID,
            hint="Pass hostname only (e.g. gitlab.example.internal)",
        )
    return cleaned


def validate_project_path(project: str) -> str:
    cleaned = (project or "").strip().strip("/")
    if not cleaned or "/" not in cleaned or "//" in cleaned or any(seg in (".", "..", "") for seg in cleaned.split("/")):
        raise TGitlabError(
            "invalid_project",
            f"Invalid GitLab project path: {project!r}",
            exit_code=EXIT_INVALID,
            hint="Pass group/project path (e.g. team/service)",
        )
    return cleaned


def validate_sha(sha: str, label: str = "--expected-sha") -> str:
    cleaned = (sha or "").strip().lower()
    if not SHA_RE.fullmatch(cleaned):
        raise TGitlabError(
            "invalid_sha",
            f"{label} must be a 40-character lowercase hex SHA",
            exit_code=EXIT_INVALID,
            hint=f"Run `git rev-parse HEAD` and pass full 40-hex SHA to {label}",
        )
    return cleaned


def validate_branch(branch: str, label: str = "branch") -> str:
    cleaned = (branch or "").strip()
    if (
        not cleaned
        or not BRANCH_RE.fullmatch(cleaned)
        or ".." in cleaned
        or cleaned.startswith(("-", "/"))
        or cleaned.endswith("/")
    ):
        raise TGitlabError(
            "invalid_branch",
            f"{label} is not a valid Git branch name: {branch!r}",
            exit_code=EXIT_INVALID,
        )
    return cleaned


def validate_op_id(op_id: str) -> str:
    cleaned = (op_id or "").strip()
    if not OP_ID_RE.fullmatch(cleaned):
        raise TGitlabError(
            "invalid_op_id",
            "--op-id must match ^[A-Za-z0-9._-]{4,64}$",
            exit_code=EXIT_INVALID,
        )
    return cleaned


def validate_job_id(job_id: str | int) -> int:
    if isinstance(job_id, bool):
        raise TGitlabError(
            "invalid_job_id",
            f"Job ID must be a positive integer, got {job_id!r}",
            exit_code=EXIT_INVALID,
        )
    text = str(job_id or "").strip()
    if not JOB_ID_RE.fullmatch(text):
        raise TGitlabError(
            "invalid_job_id",
            f"Job ID must be a positive integer, got {job_id!r}",
            exit_code=EXIT_INVALID,
        )
    return int(text)


def build_next_actions(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep at most ONE suggestion per action kind (AC6)."""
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


def valid_note_id(value: object) -> bool:
    return type(value) is int and value > 0
