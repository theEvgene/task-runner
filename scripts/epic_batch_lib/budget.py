"""Secret redaction and strict byte-budget fitting for epic batch output."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:glpat|glrt|gldt|glsa|gloas)-[A-Za-z0-9_.-]{6,}"),
    re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,})"),
    re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(PRIVATE-TOKEN|Authorization)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(
        r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|session[_-]?cookie)\s*[:=]\s*[^\s,;\"']+"
    ),
)


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    result = str(text)
    result = _SECRET_PATTERNS[0].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[1].sub("<redacted-token>", result)
    result = _SECRET_PATTERNS[2].sub(r"\1 <redacted>", result)
    result = _SECRET_PATTERNS[3].sub(r"\1: <redacted>", result)
    result = _SECRET_PATTERNS[4].sub(r"\1=<redacted>", result)
    return result


def clip_text(text: Any, limit: int) -> str:
    cleaned = str(text or "").replace("\x00", "")
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    return cleaned[: max(0, limit - 3)] + "..."


def redact_deep(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_deep(item) for item in value]
    if isinstance(value, tuple):
        return [redact_deep(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            clean_key = redact_secrets(str(key))
            out[clean_key] = redact_deep(item)
        return out
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_secrets(str(value))


def encoded_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def serialized_bytes(value: Any) -> int:
    return len(encoded_json(value).encode("utf-8"))


def _compact_failure(failure: Any, *, message_limit: int = 120) -> Any:
    if not isinstance(failure, dict):
        return failure
    out = {
        key: failure[key]
        for key in ("stage", "target", "code", "exit_code")
        if key in failure
    }
    if isinstance(failure.get("message"), str):
        out["message"] = clip_text(failure["message"], message_limit)
    if isinstance(failure.get("hint"), str) and message_limit > 120:
        out["hint"] = clip_text(failure["hint"], 160)
    if isinstance(failure.get("recovery"), dict):
        out["recovery"] = failure["recovery"]
    if isinstance(failure.get("details"), dict) and message_limit > 120:
        out["details"] = failure["details"]
    return out


def _strip_excerpts(details: dict[str, Any]) -> None:
    files = details.get("files")
    if isinstance(files, dict):
        for entry in files.values():
            if isinstance(entry, dict):
                if entry.pop("excerpt", None) is not None:
                    entry["excerpt_omitted"] = True
    epic = details.get("epic")
    if isinstance(epic, dict):
        if epic.pop("description_excerpt", None) is not None:
            epic["description_omitted"] = True
    subtasks = details.get("subtasks")
    if isinstance(subtasks, dict):
        for entry in subtasks.values():
            if isinstance(entry, dict) and entry.pop("description_excerpt", None) is not None:
                entry["description_omitted"] = True


def _addresses_only(details: dict[str, Any]) -> None:
    _strip_excerpts(details)
    files = details.get("files")
    if isinstance(files, dict):
        compact_files: dict[str, Any] = {}
        for key, entry in files.items():
            if not isinstance(entry, dict):
                continue
            compact: dict[str, Any] = {}
            for field in ("mr_url", "path", "old_path", "new_path", "openapi", "dto", "address"):
                if field in entry:
                    compact[field] = entry[field]
            if entry.get("excerpt_omitted"):
                compact["excerpt_omitted"] = True
            compact_files[key] = compact
        details["files"] = compact_files
    subtasks = details.get("subtasks")
    if isinstance(subtasks, dict):
        compact_subtasks: dict[str, Any] = {}
        for key, entry in subtasks.items():
            if not isinstance(entry, dict):
                compact_subtasks[key] = entry
                continue
            compact_sub: dict[str, Any] = {}
            for field in ("key", "summary", "status", "parent", "extract_address"):
                if field in entry:
                    compact_sub[field] = entry[field]
            compact_subtasks[key] = compact_sub
        details["subtasks"] = compact_subtasks
    mrs = details.get("mrs")
    if isinstance(mrs, dict):
        compact_mrs: dict[str, Any] = {}
        for key, entry in mrs.items():
            if not isinstance(entry, dict):
                compact_mrs[key] = entry
                continue
            compact_mr: dict[str, Any] = {}
            for field in ("url", "ok", "sha", "diff_address", "error", "recovery"):
                if field in entry:
                    compact_mr[field] = entry[field]
            files_list = entry.get("openapi_dto_files")
            if isinstance(files_list, list):
                compact_mr["openapi_dto_files_count"] = entry.get(
                    "openapi_dto_files_count", len(files_list)
                )
                compact_mr["openapi_dto_files"] = files_list[:8]
            compact_mrs[key] = compact_mr
        details["mrs"] = compact_mrs
    epic = details.get("epic")
    if isinstance(epic, dict):
        compact_epic: dict[str, Any] = {}
        for field in (
            "key",
            "summary",
            "status",
            "assignee",
            "flagged",
            "parent",
            "extract_address",
        ):
            if field in epic:
                compact_epic[field] = epic[field]
        details["epic"] = compact_epic


def _minimal_details(result: dict[str, Any], details: dict[str, Any]) -> None:
    _addresses_only(details)
    files = details.get("files")
    if isinstance(files, dict) and len(files) > 5:
        kept = dict(list(files.items())[:5])
        details["files"] = kept
        details["files_omitted"] = max(0, len(files) - 5)
    elif isinstance(files, dict):
        details["files"] = {}
    epic = details.get("epic")
    details["epic"] = {"key": epic.get("key") if isinstance(epic, dict) else result.get("epic")}
    subtasks = details.get("subtasks")
    if isinstance(subtasks, dict):
        compact_subtasks = {}
        for key, entry in subtasks.items():
            if isinstance(entry, dict):
                compact_subtasks[key] = {
                    k: entry[k]
                    for k in ("key", "summary", "status")
                    if k in entry
                }
        details["subtasks"] = compact_subtasks
    mrs = details.get("mrs")
    if isinstance(mrs, dict):
        compact_mrs = {}
        for key, entry in mrs.items():
            if isinstance(entry, dict):
                item = {"url": entry.get("url", key), "ok": entry.get("ok")}
                if "diff_address" in entry:
                    item["diff_address"] = entry["diff_address"]
                if "error" in entry:
                    item["error"] = entry["error"]
                compact_mrs[key] = item
        details["mrs"] = compact_mrs
    result["next_actions"] = list(result.get("next_actions") or [])[:3]
    failures = result.get("failures")
    if isinstance(failures, list) and len(failures) > 5:
        result["failures"] = [_compact_failure(item) for item in failures[:5]]
        result["failures_omitted"] = len(failures) - 5


def _summary_only(result: dict[str, Any]) -> None:
    details = result.get("details")
    if not isinstance(details, dict):
        details = {}
    mrs = details.get("mrs") if isinstance(details.get("mrs"), dict) else {}
    kept_mrs = {}
    for key, entry in list(mrs.items())[:5]:
        if isinstance(entry, dict):
            kept_mrs[key] = {
                k: entry[k]
                for k in ("url", "ok", "diff_address", "error")
                if k in entry
            }
    result["details"] = {
        "epic": {"key": result.get("epic")},
        "mrs": kept_mrs,
    }
    failures = result.get("failures")
    if isinstance(failures, list):
        result["failures"] = [_compact_failure(item) for item in failures[:2]]
        if len(failures) > 2:
            result["failures_omitted"] = len(failures) - 2
    result["next_actions"] = []
    recovery = result.get("recovery")
    if isinstance(recovery, dict):
        result["recovery"] = {
            k: recovery[k]
            for k in ("same_job_id_only", "resubmit", "job_id")
            if k in recovery
        }


def _final_fallback(result: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    details = result.get("details") if isinstance(result.get("details"), dict) else {}
    mrs = details.get("mrs") if isinstance(details.get("mrs"), dict) else {}
    compact_mrs: dict[str, Any] = {}
    for key, entry in list(mrs.items())[:8]:
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {"url": entry.get("url", key), "ok": entry.get("ok")}
        address = entry.get("diff_address")
        if isinstance(address, dict):
            compact_address = {
                k: address[k]
                for k in ("handle", "total_chunks", "read_chunks")
                if k in address
            }
            if compact_address:
                item["diff_address"] = compact_address
        compact_mrs[key] = item
    minimal_summary = {}
    for key in (
        "epic",
        "epic_summary",
        "subtask_count",
        "subtasks_read",
        "mr_count",
        "mrs_read",
        "openapi_dto_files",
        "partial_failures",
    ):
        if key in summary:
            minimal_summary[key] = summary[key]
    minimal_summary["complete"] = False
    minimal_summary["truncated"] = True
    minimal_summary["max_bytes"] = max_bytes
    fallback: dict[str, Any] = {
        "schema": result.get("schema"),
        "ok": False,
        "epic": result.get("epic"),
        "summary": minimal_summary,
        "details": {"epic": {"key": result.get("epic")}, "mrs": compact_mrs},
        "failures": [],
        "truncations": [
            {
                "reason": "byte_budget_exceeded",
                "stage": "final_fallback",
                "max_bytes": max_bytes,
            }
        ],
        "recovery": {"same_job_id_only": True, "resubmit": False},
    }
    while serialized_bytes(fallback) + 1 > max_bytes and fallback["details"]["mrs"]:
        fallback["details"]["mrs"].popitem()
    if serialized_bytes(fallback) + 1 > max_bytes:
        fallback["summary"] = {
            "epic": result.get("epic"),
            "complete": False,
            "truncated": True,
            "max_bytes": max_bytes,
        }
    if serialized_bytes(fallback) + 1 > max_bytes:
        fallback.pop("truncations", None)
    if serialized_bytes(fallback) + 1 > max_bytes:
        fallback.pop("details", None)
    return fallback


def fit_result(result: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Return redacted JSON result whose encoded bytes plus newline fit max_bytes."""
    redacted = redact_deep(result)
    if serialized_bytes(redacted) + 1 <= max_bytes:
        return redacted

    levels = (
        ("stripped_excerpts", _strip_excerpts),
        ("addresses_only", _addresses_only),
        ("minimal_details", _minimal_details),
        ("summary_only", _summary_only),
    )
    for stage, mutate in levels:
        candidate = copy.deepcopy(redacted)
        details = candidate.get("details")
        if mutate in (_strip_excerpts, _addresses_only):
            if isinstance(details, dict):
                mutate(details)
        elif mutate is _minimal_details:
            mutate(candidate, details if isinstance(details, dict) else {})
        else:
            mutate(candidate)
        if stage != "stripped_excerpts":
            candidate["ok"] = False
        events = candidate.get("truncations")
        if not isinstance(events, list):
            events = []
            candidate["truncations"] = events
        events.append(
            {
                "reason": "byte_budget_exceeded",
                "stage": stage,
                "max_bytes": max_bytes,
            }
        )
        summary = candidate.setdefault("summary", {})
        summary["truncated"] = True
        summary["complete"] = False
        candidate["ok"] = False
        if serialized_bytes(candidate) + 1 <= max_bytes:
            return candidate
    return _final_fallback(redacted, max_bytes)
