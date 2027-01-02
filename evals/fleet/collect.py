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
CRITICAL_KINDS = frozenset(("jira-compact", "lan-timeout", "missing-command"))

SESSION_KEYS = (
    "session", "session_id", "sessionId", "sessionID",
    "thread_id", "threadId", "threadID", "conversation_id", "conversationId",
    "run_id", "runId", "op_id", "opId",
)
SESSION_CONTAINERS = ("payload", "metadata", "meta")

_JIRA_COMPACT = re.compile(
    r"--compact\b|\bjira\b[^\n\r]{0,120}\bcompact\b|\bcompact\b[^\n\r]{0,120}\bjira\b",
    re.IGNORECASE,
)
_TIMEOUT = re.compile(
    r"\b(?:timeout|timed[\s_-]*out|deadline\s+exceeded|expired|ETIMEDOUT)\b"
    r"|--timeout-seconds\b|\btimeout_seconds\b|\bTimeoutExpired\b",
    re.IGNORECASE,
)
_MISSING_COMMAND = re.compile(
    r"\bunknown\s+(?:sub)?command\b|\bcommand\s+not\s+found\b"
    r"|\bno\s+such\s+command\b|\bmissing\s+command\b"
    r"|\bunrecognized\s+command\b|\binvalid\s+choice\b"
    r"|\bnot\s+recognized\s+as\b[^\n\r]{0,80}\b(?:command|cmdlet|executable|program)\b",
    re.IGNORECASE,
)
_FAILURE_STATUSES = {
    "failed", "failure", "error", "errored", "timed_out", "timedout",
    "timeout", "denied", "rejected", "cancelled", "canceled", "aborted",
}
_NON_TOOL_ITEM_TYPES = {
    "agent_message", "assistant_message", "reasoning", "user_message",
    "system_message", "plan",
}
_NON_EVENT_CODEX_TYPES = {
    "thread.started", "thread.completed", "turn.started", "turn.completed",
    "turn.failed", "item.started", "item.completed", "item.failed", "error",
}
_NON_CORRECTION_TYPES = {
    "thread.started", "thread.completed", "turn.started", "turn.completed",
    "agent_message", "assistant_message", "reasoning",
}
_SKIP_TEXT_KEYS = {
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId",
    "threadID", "conversation_id", "conversationId", "id", "item_id", "itemId",
    "path", "file", "filename", "cwd", "root", "repo", "repository", "sha",
    "sha256", "hash", "digest", "timestamp", "created_at", "recorded_at",
    "updated_at", "started_at", "ended_at",
}
_KIND_ALIASES = {
    "jira-compact": "jira-compact",
    "jiracompact": "jira-compact",
    "jira": "jira-compact",
    "lan-timeout": "lan-timeout",
    "lantimeout": "lan-timeout",
    "timeout": "lan-timeout",
    "missing-command": "missing-command",
    "missingcommand": "missing-command",
    "unknown-command": "missing-command",
    "unknowncommand": "missing-command",
    "generic": "generic",
    "generic-failure": "generic",
    "other": "generic",
}


def hash_session(value: Any) -> str:
    """Return the stable SHA-256 identifier used for all emitted records."""
    text = "" if value is None else str(value).strip()
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _normalize_label(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def classify_kind(texts: Iterable[str], explicit: Any = None) -> str:
    """Map failure text and optional explicit labels to one fixed kind."""
    normalized = _normalize_label(explicit)
    if normalized in _KIND_ALIASES:
        return _KIND_ALIASES[normalized]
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
        container = None
        for key in ("events", "rows", "records"):
            if isinstance(value.get(key), list):
                container = value[key]
                break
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
        if isinstance(nested, dict):
            value = _first(nested, keys)
            if value is not None:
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
    for source in (record, *(
        record.get(container) for container in SESSION_CONTAINERS
        if isinstance(record.get(container), dict)
    )):
        if name in source:
            parsed = _as_bool(source[name])
            if parsed is not None:
                return parsed
        labels = source.get("labels")
        if isinstance(labels, list) and name in {
            str(label).strip().lower() for label in labels
        }:
            return True
    return None


def _explicit_critical(record: dict[str, Any]) -> bool | None:
    direct = _explicit_bool(record, "critical")
    if direct is not None:
        return direct
    severity = _lookup(record, ("severity", "priority"))
    if isinstance(severity, str):
        normalized = severity.strip().lower()
        if normalized in {"critical", "blocker", "fatal", "high", "severe"}:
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
    if any(token in normalized for token in ("user", "human", "operator")):
        return "user"
    if any(token in normalized for token in ("review", "reviewer", "critic")):
        return "review"
    if any(token in normalized for token in ("journal", "timing", "timeline")):
        return "journal"
    if any(token in normalized for token in ("codex", "openai", "rollout")):
        return "codex"
    if any(token in normalized for token in ("t3", "thread")):
        return "t3"
    return None


def infer_source(record: dict[str, Any], path_hint: str) -> str:
    """Resolve a fixed source label, ignoring unknown input strings."""
    for key in ("source", "origin", "producer", "channel", "runtime", "provider", "platform"):
        resolved = _source_from_label(record.get(key))
        if resolved:
            return resolved
    for container in SESSION_CONTAINERS:
        nested = record.get(container)
        if isinstance(nested, dict):
            for key in ("source", "origin", "producer", "channel", "runtime", "provider"):
                resolved = _source_from_label(nested.get(key))
                if resolved:
                    return resolved
    for key in ("role", "actor", "author", "speaker", "kind", "type", "event", "category", "schema"):
        resolved = _source_from_label(record.get(key))
        if resolved:
            return resolved
    resolved = _source_from_label(path_hint)
    if resolved:
        return resolved
    if isinstance(record.get("item"), dict) or record.get("type") in _NON_EVENT_CODEX_TYPES:
        return "codex"
    return "t3"


def _raw_session(record: dict[str, Any], context: str | None, *, allow_id: bool) -> str | None:
    value = _lookup(record, SESSION_KEYS)
    if value is not None and str(value).strip():
        return str(value).strip()
    if allow_id:
        value = _lookup(record, ("id",))
        if value is not None and str(value).strip():
            return str(value).strip()
    if context:
        return context
    return None


def _exit_code(record: dict[str, Any]) -> int | None:
    for key in ("exit_code", "exitCode", "returncode", "return_code", "process_exit_code"):
        value = record.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _tool_failure(item: dict[str, Any]) -> bool:
    item_type = str(item.get("type") or "").strip().lower()
    if item_type in _NON_TOOL_ITEM_TYPES:
        return False
    code = _exit_code(item)
    if code is not None and code != 0:
        return True
    status = str(_first(item, ("status", "state", "outcome")) or "").strip().lower()
    if status in _FAILURE_STATUSES:
        return True
    if _lookup(item, ("error", "error_message", "failure")) not in (None, "", False, [], {}):
        return True
    if _first(item, ("success", "ok")) is False:
        return True
    if code == 0 or status in {"ok", "success", "completed", "passed", "done"}:
        return False
    if item_type in {"command_execution", "tool_call", "function_call", "mcp_tool_call"}:
        texts = list(_text_values(item))
        kind = classify_kind(texts)
        return kind != "generic"
    return False


def _codex_failure(record: dict[str, Any], path_hint: str, context: str | None) -> dict[str, Any] | None:
    event_type = str(record.get("type") or "").strip().lower()
    item = record.get("item") if isinstance(record.get("item"), dict) else None
    if item is not None:
        if event_type in {"item.started"}:
            return None
        if not _tool_failure(item):
            return None
        candidate = item
        raw_session = _raw_session(record, context, allow_id=False) or path_hint
        explicit = _first(item, ("failure_kind", "failureKind", "category", "classification"))
        critical = _explicit_critical(item)
        regression = _explicit_bool(item, "regression")
        if critical is None:
            critical = _explicit_critical(record)
        if regression is None:
            regression = _explicit_bool(record, "regression")
    elif event_type in {"error", "turn.failed"}:
        candidate = record
        raw_session = _raw_session(record, context, allow_id=False) or path_hint
        explicit = _first(record, ("failure_kind", "failureKind", "category", "classification"))
        critical = _explicit_critical(record)
        regression = _explicit_bool(record, "regression")
    else:
        direct_failure = (
            _tool_failure(record)
            and any(key in record for key in (
                "command", "cmd", "command_execution", "tool_call",
                "function_call", "mcp_tool_call", "exit_code", "returncode",
            ))
        )
        if not direct_failure:
            return None
        candidate = record
        raw_session = _raw_session(record, context, allow_id=False) or path_hint
        explicit = _first(record, ("failure_kind", "failureKind", "category", "classification"))
        critical = _explicit_critical(record)
        regression = _explicit_bool(record, "regression")
    texts = list(_text_values(candidate))
    if not texts:
        texts = list(_text_values(record))
    kind = classify_kind(texts, explicit)
    return {
        "session": hash_session(raw_session),
        "kind": kind,
        "source": "codex",
        "critical": kind in CRITICAL_KINDS if critical is None else bool(critical),
        "regression": False if regression is None else bool(regression),
    }


def _looks_like_non_correction(record: dict[str, Any]) -> bool:
    event_type = str(_first(record, ("type", "event", "kind", "category")) or "").strip().lower()
    if event_type in _NON_CORRECTION_TYPES:
        return True
    role = str(_first(record, ("role", "actor", "author", "speaker")) or "").strip().lower()
    if role in {"assistant", "agent", "system", "model"}:
        markers = ("correction", "feedback", "review")
        fields = str(record.get("type") or "").lower() + " " + str(record.get("schema") or "").lower()
        return not any(marker in fields for marker in markers)
    return False


def _correction_failure(
    record: dict[str, Any], source: str, path_hint: str, context: str | None,
) -> dict[str, Any] | None:
    if source == "codex":
        return None
    if _looks_like_non_correction(record):
        return None
    texts = list(_text_values(record))
    if not texts:
        return None
    explicit = _first(
        record,
        ("failure_kind", "failureKind", "category", "classification", "kind"),
    )
    kind = classify_kind(texts, explicit)
    raw_session = _raw_session(record, context, allow_id=True) or path_hint
    critical = _explicit_critical(record)
    regression = _explicit_bool(record, "regression")
    return {
        "session": hash_session(raw_session),
        "kind": kind,
        "source": source,
        "critical": kind in CRITICAL_KINDS if critical is None else bool(critical),
        "regression": True if regression is None else bool(regression),
    }


def collect_records(records: Iterable[dict[str, Any]], *, path_hint: str = "") -> list[dict[str, Any]]:
    """Collect fixed-shape records from decoded event dictionaries."""
    collected: list[dict[str, Any]] = []
    context: str | None = None
    for record in records:
        if not isinstance(record, dict):
            continue
        record_source = infer_source(record, path_hint)
        top_session = _raw_session(record, None, allow_id=False)
        if top_session:
            context = top_session
        event_type = str(record.get("type") or "").strip().lower()
        if event_type == "thread.started":
            started = _raw_session(record, None, allow_id=False)
            if started:
                context = started
            continue
        if record_source == "codex":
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
    text = source.read_text(encoding="utf-8-sig", errors="replace")
    return collect_text(text, path_hint=source.name)


def collect_files(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for path in paths:
        collected.extend(collect_file(path))
    return collected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect hashed, label-only failure events from fleet JSONL files.",
    )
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
