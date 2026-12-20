"""Subprocess adapters around existing t-jira and t-gitlab CLIs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import MAX_HINT_CHARS, MAX_MESSAGE_CHARS
from .budget import clip_text

ISSUE_KEY_RE = re.compile(r"^LEL-\d+$")
MR_URL_RE = re.compile(
    r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/[A-Za-z0-9._~%/-]+?/-/merge_requests/[1-9][0-9]*(?:/[A-Za-z]+)?"
)
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?$")
OPENAPI_PATH_RE = re.compile(
    r"(?:^|[/._-])(?:openapi|swagger)(?:[/._-]|$)", re.IGNORECASE
)
OPENAPI_CONTENT_RE = re.compile(
    r"""["']?(?:openapi|swagger)["']?\s*:\s*["']?\d""", re.IGNORECASE
)
DTO_PATH_RE = re.compile(
    r"(?:^|[/._-])(?:dto|dtos|dto[-_][a-z0-9_-]+)(?:[/._-]|$)", re.IGNORECASE
)
DTO_CAMEL_RE = re.compile(r"(?:Dto|DTO)(?:Model|s)?(?:\.[A-Za-z0-9]+)?$")
DTO_CONTENT_RE = re.compile(r"\b(?:class|interface|record|struct)\s+\w*(?:Dto|DTO)\b")


def normalize_issue_key(raw: str) -> str:
    key = str(raw or "").strip().upper()
    if not ISSUE_KEY_RE.fullmatch(key):
        raise ValueError("epic must be an LEL issue key (LEL-<digits>)")
    return key


@dataclass
class AdapterResult:
    exit_code: int
    timed_out: bool
    payload: dict[str, Any] | None
    stderr: str
    parse_error: str | None = None


def _parse_json_output(stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    text = (stdout or "").lstrip("\ufeff").strip()
    if not text:
        return None, "empty_stdout"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for line in reversed(lines):
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed, None
        return None, "invalid_json"
    if not isinstance(parsed, dict):
        return None, "json_not_object"
    return parsed, None


class AdapterClient:
    """Runs only local read commands through the existing repo CLIs."""

    def __init__(
        self,
        *,
        repo_root: Path,
        timeout: float,
        chunk_dir: str | None = None,
        jira_argv: list[str] | None = None,
        gitlab_argv: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.timeout = float(timeout)
        self.chunk_dir = chunk_dir
        self.jira_argv = list(
            jira_argv
            or ["node", str(self.repo_root / "scripts" / "t-jira.mjs")]
        )
        self.gitlab_argv = list(
            gitlab_argv
            or [
                sys.executable,
                "-X",
                "utf8",
                str(self.repo_root / "scripts" / "t-gitlab.py"),
            ]
        )
        self.env = dict(os.environ if env is None else env)

    def _run(self, argv: list[str], *, add_ca: bool = False) -> AdapterResult:
        env = dict(self.env)
        if add_ca:
            env.setdefault("NODE_USE_SYSTEM_CA", "1")
        try:
            completed = subprocess.run(
                argv,
                cwd=str(self.repo_root),
                capture_output=True,
                timeout=self.timeout,
                env=env,
            )
            stdout = (completed.stdout or b"").decode("utf-8", errors="replace")
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace")
            payload, parse_error = _parse_json_output(stdout)
            return AdapterResult(
                exit_code=int(completed.returncode),
                timed_out=False,
                payload=payload,
                stderr=stderr,
                parse_error=parse_error,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            payload, parse_error = _parse_json_output(stdout)
            return AdapterResult(
                exit_code=-1,
                timed_out=True,
                payload=payload,
                stderr=stderr,
                parse_error=parse_error or "timeout",
            )
        except OSError as exc:
            return AdapterResult(
                exit_code=127,
                timed_out=False,
                payload=None,
                stderr=str(exc),
                parse_error="adapter_launch_failed",
            )

    def jira(self, args: list[str]) -> AdapterResult:
        argv = [*self.jira_argv, *args, "--mode", "lenovo-local", "--json"]
        return self._run(argv, add_ca=True)

    def gitlab(self, args: list[str]) -> AdapterResult:
        argv = [*self.gitlab_argv, *args, "--mode", "lenovo-local"]
        if self.chunk_dir:
            argv.extend(["--chunk-dir", self.chunk_dir])
        return self._run(argv)


def _safe_details(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    err = payload.get("error")
    if not isinstance(err, dict):
        return {}
    details = err.get("details")
    if not isinstance(details, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("op_id", "job_id", "status", "outcome", "comprehensive"):
        value = details.get(key)
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (str, int, float)):
            out[key] = clip_text(str(value), 120)
    lan = details.get("lan_job_status")
    if isinstance(lan, dict):
        out["lan_job_status"] = {
            k: clip_text(str(lan[k]), 120)
            for k in ("outcome", "jobId")
            if isinstance(lan.get(k), (str, int))
        }
    return out


def failure_from_result(
    result: AdapterResult, *, stage: str, target: str
) -> dict[str, Any] | None:
    """Map a CLI result into a compact, redaction-ready failure record."""
    payload = result.payload if isinstance(result.payload, dict) else None
    err = payload.get("error") if payload and isinstance(payload.get("error"), dict) else {}
    code = err.get("code") if isinstance(err.get("code"), str) else None
    details: dict[str, Any] = {}
    hint: str | None = None
    if result.timed_out:
        code = "adapter_timeout"
        message = "local read adapter timed out"
    elif result.exit_code == 0 and payload is not None and payload.get("ok") is False:
        code = code or "adapter_reported_failure"
        message = (
            err.get("message")
            if isinstance(err.get("message"), str)
            else "adapter returned ok=false"
        )
        hint = err.get("hint") if isinstance(err.get("hint"), str) else None
        details = _safe_details(payload)
    elif result.exit_code == 0 and payload is not None and not code:
        return None
    elif result.exit_code == 0 and payload is None:
        code = result.parse_error or "adapter_invalid_output"
        message = result.stderr.strip() or code
    else:
        if code is None:
            if payload is None:
                code = result.parse_error or f"adapter_exit_{result.exit_code}"
            elif result.exit_code == 6:
                code = "incomplete_result"
            elif isinstance(payload.get("error_code"), str):
                code = payload["error_code"]
            else:
                code = f"adapter_exit_{result.exit_code}"
        message = (
            err.get("message")
            if isinstance(err.get("message"), str)
            else (result.stderr.strip() or result.parse_error or "adapter failed")
        )
        hint = err.get("hint") if isinstance(err.get("hint"), str) else None
        details = _safe_details(payload)
        if result.exit_code == 6 and code == "incomplete_result" and not message:
            message = "adapter reported an incomplete bounded result"

    failure: dict[str, Any] = {
        "stage": stage,
        "target": target,
        "code": code,
        "exit_code": None if result.timed_out else result.exit_code,
        "message": clip_text(message, MAX_MESSAGE_CHARS),
    }
    if hint:
        failure["hint"] = clip_text(hint, MAX_HINT_CHARS)
    if details:
        failure["details"] = details
    if code == "bridge_fetch_timeout":
        job_id = details.get("job_id") if isinstance(details.get("job_id"), str) else None
        failure["recovery"] = {
            "action": "resume_same_job",
            "same_job_id_only": True,
            "resubmit": False,
            **({"job_id": job_id} if job_id else {}),
            "instruction": (
                "Re-read the original signed job_id result; never submit another job."
            ),
        }
    return failure


def canonical_mr_url(raw: str) -> str | None:
    text = str(raw or "").strip().rstrip(".,;:!?)]}>'\"")
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password:
        return None
    netloc = parts.netloc.lower()
    if not netloc or not HOST_RE.fullmatch(netloc):
        return None
    marker = "/-/merge_requests/"
    path = parts.path.rstrip("/")
    head, sep, tail = path.partition(marker)
    if not sep or not head.startswith("/"):
        return None
    project = head.strip("/")
    segments = project.split("/")
    if not project or any(seg in ("", ".", "..") for seg in segments):
        return None
    iid = tail.split("/", 1)[0]
    if not re.fullmatch(r"[1-9][0-9]*", iid):
        return None
    return f"https://{netloc}/{project}{marker}{iid}"


def extract_mr_urls(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        except (TypeError, ValueError):
            return []
    found: list[str] = []
    for match in MR_URL_RE.finditer(text[:2_000_000]):
        canonical = canonical_mr_url(match.group(0))
        if canonical and canonical not in found:
            found.append(canonical)
    return found


def is_openapi_change(path: str, diff_text: str) -> bool:
    if OPENAPI_PATH_RE.search(path.replace("\\", "/")):
        return True
    return bool(OPENAPI_CONTENT_RE.search((diff_text or "")[:4000]))


def is_dto_change(path: str, diff_text: str) -> bool:
    normalized = path.replace("\\", "/")
    if DTO_PATH_RE.search(normalized):
        return True
    base = normalized.rsplit("/", 1)[-1]
    if DTO_CAMEL_RE.search(base):
        return True
    return bool(DTO_CONTENT_RE.search((diff_text or "")[:4000]))
