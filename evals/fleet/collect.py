"""Collect sanitized fleet failure events without retaining raw text.

The CLI reads JSONL (or a JSON array/object) files and emits only records with
the fixed shape ``{session, kind, source, critical, regression}``.  Session
identifiers are hashed with SHA-256; free-form messages, commands and errors are
used only in memory for classification and are never included in the output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Iterator

FIELDS = ("session", "kind", "source", "critical", "regression")
KINDS = ("jira-compact", "lan-timeout", "missing-command", "generic")
SOURCES = ("codex", "t3", "journal", "review", "user")

SESSION_KEYS = (
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "run_id", "runId", "op_id", "opId",
)
SESSION_CONTAINERS = ("payload", "metadata", "meta")

_JIRA_COMPACT = re.compile(
    r"--compact\b|\bjira\b[^\n\r]{0,120}\bcompact\b|\bcompact\b[^\n\r]{0,120}\bjira\b", re.I)
_TIMEOUT = re.compile(
    r"\b(?:timeout|timed[\s_-]*out|deadline\s+exceeded|expired|ETIMEDOUT)\b"
    r"|--timeout-seconds\b|\btimeout_seconds\b|\bTimeoutExpired\b", re.I)
_MISSING_COMMAND = re.compile(
    r"\bunknown\s+(?:sub)?command\b|\bcommand\s+not\s+found\b|\bno\s+such\s+command\b"
    r"|\bmissing\s+command\b|\bunrecognized\s+command\b|\binvalid\s+choice\b"
    r"|\bnot\s+recognized\s+as\b[^\n\r]{0,80}\b(?:command|cmdlet|executable|program)\b", re.I)
_EXIT_CODE_TEXT = re.compile(
    r"\b(?:(?:process|command|shell|program)\s+(?:exited|terminated|finished)\s+with\s+"
    r"(?:an?\s+)?(?:exit\s+)?(?:code|status)"
    r"|exit(?:ed)?\s+(?:with\s+)?(?:an?\s+)?(?:exit\s+)?(?:code|status)"
    r"|return(?:ed)?\s+(?:with\s+)?(?:an?\s+)?(?:exit\s+)?(?:code|status)"
    r"|exit[ _-]?code)\b\s*[:=]?\s*(-?\d+)\b", re.I)
_FAILURE_STATUSES = {
    "failed", "failure", "error", "errored", "timed_out", "timedout", "timeout",
    "denied", "rejected", "cancelled", "canceled", "aborted",
}
_NON_TOOL_ITEM_TYPES = {
    "agent_message", "assistant_message", "reasoning", "user_message", "system_message", "plan",
}
_NON_EVENT_CODEX_TYPES = {
    "session_meta", "response_item", "thread.started", "thread.completed", "turn.started",
    "turn.completed", "turn.failed", "item.started", "item.completed", "item.failed", "error",
}
_NON_CORRECTION_TYPES = {
    "thread.started", "thread.completed", "turn.started", "turn.completed",
    "agent_message", "assistant_message", "reasoning", "metadata",
}
_SUCCESS_STATUSES = {
    "ok", "success", "succeeded", "completed", "complete", "passed", "pass",
    "resolved", "accepted", "approved", "done",
}
_NON_FAILURE_LABELS = _SUCCESS_STATUSES | {"unknown", "pending", "unverified", "inconclusive"}
_FAILURE_LABELS = _FAILURE_STATUSES | {
    "timed-out", "changes-requested", "request-changes", "needs-work", "blocked",
}
_CORRECTION_MARKERS = (
    "correction", "corrective", "feedback", "failure", "failed", "error", "incident",
    "regression", "rejected", "rejection", "denied", "defect", "bug", "blocking",
    "finding", "changes-requested", "request-changes",
)
_SKIP_TEXT_KEYS = {
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "id", "item_id", "itemId", "call_id", "callId",
    "path", "file", "filename", "cwd", "root", "repo", "repository", "sha", "sha256",
    "hash", "digest", "timestamp", "created_at", "recorded_at", "updated_at", "started_at",
    "ended_at",
}
_KIND_ALIASES = {
    "jira-compact": "jira-compact", "jiracompact": "jira-compact", "jira": "jira-compact",
    "lan-timeout": "lan-timeout", "lantimeout": "lan-timeout", "timeout": "lan-timeout",
    "missing-command": "missing-command", "missingcommand": "missing-command",
    "unknown-command": "missing-command", "unknowncommand": "missing-command",
    "generic": "generic", "generic-failure": "generic", "other": "generic",
}
_KIND_KEYS = ("failure_kind", "failureKind", "category", "classification")


def hash_session(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _normalize_label(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def classify_kind(texts: Iterable[str], explicit: Any = None) -> str:
    alias = _KIND_ALIASES.get(_normalize_label(explicit))
    if alias:
        return alias
    text = "\n".join(texts)
    if not text:
        return "generic"
    if _JIRA_COMPACT.search(text):
        return "jira-compact"
    if _TIMEOUT.search(text):
        return "lan-timeout"
    if _MISSING_COMMAND.search(text):
        return "missing-command"
    return "generic"


def _flatten_records(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        for member in value:
            yield from _flatten_records(member)
    elif isinstance(value, dict):
        container = next((value[k] for k in ("events", "rows", "records")
                          if isinstance(value.get(k), list)), None)
        if container is not None:
            yield from _flatten_records(container)
        else:
            yield value


def _parse_text(text: str) -> list[dict[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []
    records: list[dict[str, Any]] = []
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        parsed = None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except (ValueError, TypeError):
                continue
            records.extend(_flatten_records(value))
        return records
    records.extend(_flatten_records(parsed))
    return records


def _text_values(value: Any, key: str | None = None) -> Iterator[str]:
    if key in _SKIP_TEXT_KEYS:
        return
    if isinstance(value, str):
        if value.strip():
            yield value
    elif isinstance(value, dict):
        for child_key, child in value.items():
            yield from _text_values(child, str(child_key))
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _text_values(child, key)


def _first(record: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return None


def _lookup(record: dict[str, Any], keys: Iterable[str]) -> Any:
    value = _first(record, keys)
    if value is not None:
        return value
    for container in SESSION_CONTAINERS:
        nested = record.get(container)
        if isinstance(nested, dict) and (value := _first(nested, keys)) is not None:
            return value
    return None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off"}:
            return False
    return None


def _explicit_bool(record: dict[str, Any], name: str) -> bool | None:
    sources = [record, *(record.get(c) for c in SESSION_CONTAINERS if isinstance(record.get(c), dict))]
    for source in sources:
        if name in source and (parsed := _as_bool(source[name])) is not None:
            return parsed
        labels = source.get("labels")
        if isinstance(labels, list) and name in {str(label).strip().lower() for label in labels}:
            return True
    return None


def _explicit_critical(record: dict[str, Any]) -> bool | None:
    direct = _explicit_bool(record, "critical")
    if direct is not None:
        return direct
    severity = _lookup(record, ("severity", "priority"))
    if isinstance(severity, str):
        normalized = severity.strip().lower()
        if normalized == "critical":
            return True
        if normalized in {"low", "info", "minor", "none"}:
            return False
    return None


def _source_from_label(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in SOURCES:
        return normalized
    for label, tokens in (
        ("user", ("user", "human", "operator")), ("review", ("review", "reviewer", "critic")),
        ("journal", ("journal", "timing", "timeline")), ("codex", ("codex", "openai", "rollout")),
        ("t3", ("t3", "thread")),
    ):
        if any(token in normalized for token in tokens):
            return label
    return None


def infer_source(record: dict[str, Any], path_hint: str) -> str:
    direct_keys = ("source", "origin", "producer", "channel", "runtime", "provider", "platform")
    for key in direct_keys:
        if resolved := _source_from_label(record.get(key)):
            return resolved
    for container in SESSION_CONTAINERS:
        nested = record.get(container)
        if isinstance(nested, dict):
            for key in direct_keys[:-1]:
                if resolved := _source_from_label(nested.get(key)):
                    return resolved
    for key in ("role", "actor", "author", "speaker", "kind", "type", "event", "category", "schema"):
        if resolved := _source_from_label(record.get(key)):
            return resolved
    if resolved := _source_from_label(path_hint):
        return resolved
    if isinstance(record.get("item"), dict) or record.get("type") in _NON_EVENT_CODEX_TYPES:
        return "codex"
    return "t3"


def _raw_session(record: dict[str, Any], context: str | None, *, allow_id: bool) -> str | None:
    value = _lookup(record, SESSION_KEYS)
    if value is None or not str(value).strip():
        value = _lookup(record, ("id",)) if allow_id else None
    if value is not None and str(value).strip():
        return str(value).strip()
    return context or None


def _exit_code(record: dict[str, Any]) -> int | None:
    for key in ("exit_code", "exitCode", "returncode", "return_code", "process_exit_code"):
        value = record.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
            return int(value.strip())
    return None


def _parse_exit_code_text(text: str) -> int | None:
    match = _EXIT_CODE_TEXT.search(text or "")
    return int(match.group(1)) if match else None


def _output_text(value: Any) -> str:
    return "\n".join(_text_values(value))


def _record_exit_code(record: dict[str, Any]) -> int | None:
    code = _exit_code(record)
    if code is not None:
        return code
    for key in ("aggregated_output", "output", "stdout", "stderr", "result"):
        if key in record:
            code = _parse_exit_code_text(_output_text(record[key]))
            if code is not None:
                return code
    return None


def _candidate_texts(value: Any) -> Iterator[str]:
    yield from _text_values(value)
    if isinstance(value, dict) and isinstance(value.get("arguments"), str):
        try:
            arguments = json.loads(value["arguments"])
        except (ValueError, TypeError):
            return
        yield from _text_values(arguments)


def _event_flags(record: dict[str, Any], *candidates: dict[str, Any]) -> tuple[bool | None, bool | None]:
    critical: bool | None = None
    regression: bool | None = None
    for candidate in (*candidates, record):
        if critical is None:
            critical = _explicit_critical(candidate)
        if regression is None:
            regression = _explicit_bool(candidate, "regression")
    return critical, regression


def _event_record(kind: str, source: str, raw_session: Any,
                  critical: bool | None, regression: bool | None) -> dict[str, Any]:
    return {
        "session": hash_session(raw_session), "kind": kind, "source": source,
        "critical": bool(critical) if critical is not None else False,
        "regression": bool(regression) if regression is not None else False,
    }


def _codex_failure(record: dict[str, Any], path_hint: str, context: str | None) -> dict[str, Any] | None:
    event_type = str(record.get("type") or "").strip().lower()
    item = record.get("item") if isinstance(record.get("item"), dict) else None
    if item is not None:
        if event_type == "item.started":
            return None
        if str(item.get("type") or "").strip().lower() in _NON_TOOL_ITEM_TYPES:
            return None
        candidate, candidates = item, [item, record]
    elif event_type in {"error", "turn.failed"}:
        return None
    else:
        tool_keys = (
            "command", "cmd", "command_execution", "tool_call",
            "function_call", "mcp_tool_call", "exit_code", "returncode",
        )
        if event_type in _NON_TOOL_ITEM_TYPES or not any(key in record for key in tool_keys):
            return None
        candidate, candidates = record, [record]
    code = _record_exit_code(candidate)
    if code is None or code == 0:
        return None
    raw_session = _raw_session(record, context, allow_id=False) or path_hint
    explicit = _first(candidate, _KIND_KEYS) or _first(record, _KIND_KEYS)
    critical, regression = _event_flags(record, *candidates)
    texts = [text for item in candidates for text in _candidate_texts(item)]
    return _event_record(classify_kind(texts, explicit), "codex", raw_session,
                         critical, regression)


def _response_item_event(record: dict[str, Any], context: str | None,
                         calls: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any] | None:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else None
    if payload is None:
        return None
    payload_type = str(payload.get("type") or "").strip().lower()
    call_id = payload.get("call_id") or payload.get("callId")
    session = context or _raw_session(record, None, allow_id=False)
    if payload_type == "function_call":
        if session and isinstance(call_id, str) and call_id:
            calls[(session, call_id)] = payload
        return None
    if payload_type != "function_call_output" or not session or not isinstance(call_id, str) or not call_id:
        return None
    call = calls.pop((session, call_id), None)
    if call is None or _parse_exit_code_text(_output_text(payload.get("output", payload))) in (None, 0):
        return None
    explicit = _first(payload, _KIND_KEYS) or _first(call, _KIND_KEYS)
    critical, regression = _event_flags(record, payload, call)
    texts = [*_candidate_texts(call), *_candidate_texts(payload)]
    return _event_record(classify_kind(texts, explicit), "codex", session,
                         critical, regression)


def _looks_like_non_correction(record: dict[str, Any]) -> bool:
    event_type = str(_first(record, ("type", "event", "kind", "category")) or "").strip().lower()
    if event_type in _NON_CORRECTION_TYPES:
        return True
    role = str(_first(record, ("role", "actor", "author", "speaker")) or "").strip().lower()
    if role in {"assistant", "agent", "system", "model"}:
        fields = " ".join(str(record.get(key) or "").lower() for key in ("type", "schema", "event"))
        return not any(marker in fields for marker in (
            "correction", "feedback", "review", "failure", "error",
        ))
    return False


def _positive_failure_evidence(record: dict[str, Any]) -> bool:
    if any(_as_bool(_lookup(record, (key,))) is True for key in ("success", "ok")):
        return False
    status_keys = ("status", "state", "outcome", "result", "verdict", "resolution")
    statuses = {
        _normalize_label(value) for key in status_keys for value in (_lookup(record, (key,)),)
        if isinstance(value, str) and value.strip()
    }
    if statuses & _NON_FAILURE_LABELS:
        return False
    if statuses & _FAILURE_LABELS:
        return True
    evidence_keys = (
        "failure_kind", "failureKind", "error", "error_message", "failure", "failures",
        "correction", "corrections", "feedback", "review_comment", "review_comments",
        "finding", "findings", "issue", "problem", "defect", "bug",
    )
    for key in evidence_keys:
        value = _lookup(record, (key,))
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized and normalized not in {"none", "null", "nil", "ok", "false", "no", "n/a"}:
                return True
        elif value not in (None, False, [], {}):
            return True
    if any(_as_bool(_lookup(record, (key,))) is True
           for key in ("blocking", "failed", "is_failure", "has_failure")):
        return True
    label_keys = ("type", "event", "kind", "category", "schema", "label", "classification")
    for key in label_keys:
        value = _lookup(record, (key,))
        if isinstance(value, str):
            normalized = _normalize_label(value)
            if any(marker in normalized for marker in _CORRECTION_MARKERS):
                return True
            if key not in {"kind", "category"} and normalized in _KIND_ALIASES:
                return True
    for key in ("kind", "category", "classification"):
        if _normalize_label(_lookup(record, (key,))) in {"jira-compact", "lan-timeout", "missing-command"}:
            return True
    return False


def _correction_failure(record: dict[str, Any], source: str, path_hint: str,
                        context: str | None) -> dict[str, Any] | None:
    if source == "codex" or _looks_like_non_correction(record) or not _positive_failure_evidence(record):
        return None
    texts = list(_text_values(record))
    if not texts:
        return None
    explicit = _first(
        record, ("failure_kind", "failureKind", "classification", "category", "kind"))
    raw_session = _raw_session(record, context, allow_id=True) or path_hint
    return _event_record(classify_kind(texts, explicit), source, raw_session,
                         _explicit_critical(record), _explicit_bool(record, "regression"))


def _session_meta_session(record: dict[str, Any]) -> str | None:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    meta_keys = (
        "id", "session_id", "sessionId", "sessionID", "thread_id", "threadId",
        "threadID", "conversation_id", "conversationId",
    )
    for container in (payload, record):
        for key in meta_keys:
            value = container.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return _raw_session(record, None, allow_id=False)


def collect_records(records: Iterable[dict[str, Any]], *, path_hint: str = "") -> list[dict[str, Any]]:
    """Collect fixed-shape records from decoded event dictionaries."""
    collected: list[dict[str, Any]] = []
    context: str | None = None
    calls: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        event_type = str(record.get("type") or "").strip().lower()
        if event_type in {"session_meta", "thread.started"}:
            session = (_session_meta_session(record) if event_type == "session_meta"
                       else _raw_session(record, None, allow_id=False))
            if session:
                if session != context:
                    calls.clear()
                context = session
            continue
        if event_type == "response_item":
            event = _response_item_event(record, context, calls)
            if event is not None:
                collected.append({field: event[field] for field in FIELDS})
            continue
        record_source = infer_source(record, path_hint)
        if record_source == "codex":
            top_session = _raw_session(record, None, allow_id=False)
            if top_session and top_session != context:
                calls.clear()
                context = top_session
            event = _codex_failure(record, path_hint, context)
        else:
            event = _correction_failure(record, record_source, path_hint, context)
        if event is not None:
            collected.append({field: event[field] for field in FIELDS})
    return collected


def collect_text(text: str, *, path_hint: str = "") -> list[dict[str, Any]]:
    return collect_records(_parse_text(text), path_hint=path_hint)


def collect_file(path: str | Path) -> list[dict[str, Any]]:
    if str(path) == "-":
        return collect_text(sys.stdin.read(), path_hint="stdin")
    source = Path(path)
    return collect_text(source.read_text(encoding="utf-8-sig", errors="replace"), path_hint=source.name)


def collect_files(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for path in paths:
        collected.extend(collect_file(path))
    return collected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect hashed, label-only failure events from fleet JSONL files.")
    parser.add_argument("files", nargs="+", help="JSONL or JSON input files ('-' for stdin)")
    args = parser.parse_args(argv)
    try:
        events = collect_files(args.files)
    except OSError as exc:
        print(f"cannot read input: {type(exc).__name__}", file=sys.stderr)
        return 2
    json.dump(events, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
