"""Sanitized fleet failure event collector."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Iterator

from command_match import CommandText, candidate_texts as _candidate_texts
from command_match import invocation_texts as _invocation_texts, invocation_verdict
import command_match as _cm
from command_match import item_outputs as _item_outputs, normalize_item_type as _normalize_item_type
from command_match import output_texts as _output_texts

FIELDS = ("session", "kind", "source", "critical", "regression")
KINDS = ("jira-compact", "lan-timeout", "missing-command", "generic")
SOURCES = ("codex", "t3", "journal", "review", "user")

SESSION_KEYS = (
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "run_id", "runId", "op_id", "opId",
)
SESSION_CONTAINERS = ("payload", "metadata", "meta")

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
    _normalize_item_type(value) for value in (
        "agent_message", "assistant_message", "reasoning", "user_message", "system_message", "plan")
}
_NON_EVENT_CODEX_TYPES = {
    "session_meta", "response_item", "thread.started", "thread.completed", "turn.started", "turn.completed",
    "turn.failed", "item.started", "item.completed", "item.failed", "error",
}
_NON_CORRECTION_TYPES = {
    "thread.started", "thread.completed", "turn.started", "turn.completed",
    "agent_message", "assistant_message", "reasoning", "metadata",
}
_SUCCESS_STATUSES = {"ok", "success", "succeeded", "completed", "complete", "passed", "pass", "resolved", "accepted", "approved", "done"}
_NON_FAILURE_LABELS = _SUCCESS_STATUSES | {"unknown", "pending", "unverified", "inconclusive", "no-findings", "no-finding"}
_FAILURE_LABELS = _FAILURE_STATUSES | {"timed-out", "changes-requested", "request-changes", "needs-work", "blocked"}
_POSITIVE_CORRECTION_LABELS = {
    "correction", "corrective", "user-correction", "review-correction", "correction-request",
    "failure", "failed", "error", "incident", "regression", "rejected", "rejection",
    "denied", "defect", "bug", "blocking", "finding", "findings", "review-finding",
    "changes-requested", "request-changes",
}
_KIND_ALIASES = {
    "jira-compact": "jira-compact", "jiracompact": "jira-compact",
    "lan-timeout": "lan-timeout", "lantimeout": "lan-timeout",
    "missing-command": "missing-command", "missingcommand": "missing-command",
    "unknown-command": "missing-command", "unknowncommand": "missing-command",
    "generic": "generic", "generic-failure": "generic", "other": "generic",
}
_KIND_KEYS = ("failure_kind", "failureKind", "category", "classification")


def hash_session(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _normalize_label(value: Any) -> str:
    return _cm.normalize_label(value)


def classify_parts(invocation: Iterable[str], diagnostics: Iterable[str],
                   explicit: Any = None) -> str:
    alias = _KIND_ALIASES.get(_normalize_label(explicit))
    if alias:
        return alias
    verdict = invocation_verdict(invocation)
    if verdict is not None:
        return verdict
    text = "\n".join(str(value) for value in diagnostics)
    if text and _MISSING_COMMAND.search(text):
        return "missing-command"
    return "generic"


def classify_kind(texts: Iterable[str], explicit: Any = None) -> str:
    values = list(texts)
    return classify_parts(
        (value for value in values if isinstance(value, CommandText)),
        (value for value in values if not isinstance(value, CommandText)), explicit)


def _flatten_records(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        for member in value:
            yield from _flatten_records(member)
    elif isinstance(value, dict):
        container = next((value[k] for k in ("events", "rows", "records") if isinstance(value.get(k), list)), None)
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
        parsed = _cm.json_loads(stripped)
    except _cm.JSON_ERRORS:
        parsed = None
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                records.extend(_flatten_records(_cm.json_loads(line)))
            except _cm.JSON_ERRORS:
                continue
        return records
    records.extend(_flatten_records(parsed))
    return records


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
        if normalized in {"true", "1", "yes", "y", "on", "false", "0", "no", "n", "off"}:
            return normalized in {"true", "1", "yes", "y", "on"}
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
    normalized = value.strip().lower() if isinstance(value, str) else ""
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
    record_type = record.get("type")
    if isinstance(record.get("item"), dict) or (
            isinstance(record_type, str) and record_type in _NON_EVENT_CODEX_TYPES):
        return "codex"
    return "t3"


def _raw_session(record: dict[str, Any], context: str | None, *, allow_id: bool) -> Any:
    return _cm.resolve_session(record, SESSION_KEYS, SESSION_CONTAINERS, context, allow_id)


def _exit_code(record: dict[str, Any]) -> int | None:
    for key in ("exit_code", "exitCode", "returncode", "return_code", "process_exit_code"):
        value = record.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            if _cm.fits_int_value(value):
                return value
            continue
        if (code := _cm.parse_int_text(value)) is not None:
            return code
    return None


def _parse_exit_code_text(text: str) -> int | None:
    match = _EXIT_CODE_TEXT.search(text or "")
    return _cm.parse_int_text(match.group(1)) if match else None


def _output_groups(record: dict[str, Any], *, item: bool = False) -> Iterator[list[str]]:
    values = _item_outputs(record) if item else (
        record[key] for key in ("aggregated_output", "output", "stdout", "stderr", "result")
        if key in record)
    for value in values:
        yield list(_output_texts(value))


def _record_exit_code(record: dict[str, Any], *, item: bool = False) -> int | None:
    code = _exit_code(record)
    if code is not None:
        return code
    for group in _output_groups(record, item=item):
        code = _parse_exit_code_text("\n".join(group))
        if code is not None:
            return code
    return None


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
        "critical": bool(critical), "regression": bool(regression),
    }


def _codex_failure(record: dict[str, Any], path_hint: str, context: str | None) -> dict[str, Any] | None:
    if "type" in record and not isinstance(record.get("type"), str):
        return None
    event_type = _cm.lower_text(record.get("type"))
    item = record.get("item") if isinstance(record.get("item"), dict) else None
    if item is not None:
        if event_type == "item.started":
            return None
        item_type = _normalize_item_type(item.get("type"))
        if not item_type or item_type in _NON_TOOL_ITEM_TYPES:
            return None
        candidate, candidates = item, [item, record]
    elif event_type in {"error", "turn.failed"}:
        return None
    else:
        tool_keys = (
            "command", "cmd", "command_execution", "tool_call",
            "function_call", "mcp_tool_call", "exit_code", "returncode",
        )
        record_type = _normalize_item_type(record.get("type"))
        if record_type in _NON_TOOL_ITEM_TYPES or ("type" in record and not record_type) or not any(
                key in record for key in tool_keys):
            return None
        candidate, candidates = record, [record]
    code = _record_exit_code(candidate, item=item is not None)
    if code is None or code == 0:
        return None
    raw_session = _raw_session(record, context, allow_id=False)
    if raw_session is _cm.INVALID_SESSION:
        return None
    raw_session = raw_session or path_hint
    explicit = _first(candidate, _KIND_KEYS) or _first(record, _KIND_KEYS)
    critical, regression = _event_flags(record, *candidates)
    kind = classify_parts(
        _invocation_texts(candidate),
        [text for group in _output_groups(candidate, item=item is not None) for text in group],
        explicit)
    return _event_record(kind, "codex", raw_session, critical, regression)


def _response_item_event(record: dict[str, Any], context: str | None, order: int,
                         calls: dict[tuple[str, str], list[Any]]) -> None:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else None
    if payload is None:
        return
    payload_type = _cm.lower_text(payload.get("type"))
    if payload_type not in {"function_call", "function_call_output"}:
        return
    call_id = payload.get("call_id") or payload.get("callId")
    containers = [record, payload] + [
        base[key] for base in (record, payload) for key in ("metadata", "meta") if isinstance(base.get(key), dict)]
    sessions = _cm.explicit_sessions(containers, SESSION_KEYS)
    if sessions is None or len(sessions) > 1:
        return
    session = sessions.pop() if sessions else context
    if not session or not isinstance(call_id, str) or not call_id:
        return
    slot = calls.setdefault((session, call_id), [None, 0, 0, None, order])
    if payload_type == "function_call":
        slot[1] += 1
        if slot[1] == 1:
            slot[0] = payload
        else:
            slot[0] = slot[3] = None
        return
    slot[2] += 1
    if slot[2] > 1:
        slot[0] = slot[3] = None
        return
    call = slot[0]
    output = list(_output_texts(payload.get("output")))
    if call is None or _parse_exit_code_text("\n".join(output)) in (None, 0):
        return
    explicit = _first(call, _KIND_KEYS)
    critical, regression = _event_flags(record, payload, call)
    slot[3] = _event_record(
        classify_parts(_invocation_texts(call), output, explicit),
        "codex", session, critical, regression)
    slot[4] = order


def _looks_like_non_correction(record: dict[str, Any]) -> bool:
    event_type = _cm.lower_text(_first(record, ("type", "event", "kind", "category")))
    if event_type in _NON_CORRECTION_TYPES:
        return True
    role = _cm.lower_text(_first(record, ("role", "actor", "author", "speaker")))
    if role in {"assistant", "agent", "system", "model"}:
        fields = " ".join(_cm.lower_text(record.get(key)) for key in ("type", "schema", "event"))
        return not any(marker in fields for marker in ("correction", "feedback", "review", "failure", "error"))
    return False


def _positive_failure_evidence(record: dict[str, Any]) -> bool:
    if any(_as_bool(_lookup(record, (key,))) is True
           for key in ("success", "ok", "no_findings", "noFindings")):
        return False
    status_keys = ("status", "state", "outcome", "result", "verdict", "resolution")
    label_keys = ("type", "event", "kind", "category", "schema", "label", "classification")
    labels = {
        _normalize_label(value) for keys in (status_keys, label_keys)
        for key in keys for value in (_lookup(record, (key,)),)
        if isinstance(value, str) and value.strip()
    }
    labels |= {_normalize_label(tag) for tag in _output_texts(_lookup(record, ("labels",)) or ())}
    if labels & _NON_FAILURE_LABELS or any(
            label.endswith(("-no-findings", "-no-finding", "-success")) for label in labels):
        return False
    if labels & _FAILURE_LABELS:
        return True
    evidence_keys = (
        "failure_kind", "failureKind", "error", "error_message", "failure", "failures", "correction",
        "corrections", "review_comment", "review_comments", "finding", "findings", "issue",
        "problem", "defect", "bug",
    )
    for key in evidence_keys:
        value = _lookup(record, (key,))
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized and normalized not in {"none", "null", "nil", "ok", "false", "no", "n/a"}:
                return True
        elif not _cm.has_malformed(value) and value not in (None, False, [], {}):
            return True
    if any(_as_bool(_lookup(record, (key,))) is True
           for key in ("blocking", "failed", "is_failure", "has_failure")):
        return True
    for key in label_keys:
        value = _normalize_label(_lookup(record, (key,)))
        if value in _POSITIVE_CORRECTION_LABELS:
            return True
        if value in _KIND_ALIASES and (key not in {"kind", "category"} or value in KINDS[:3]):
            return True
    return False


def _correction_failure(record: dict[str, Any], source: str, path_hint: str,
                        context: str | None) -> dict[str, Any] | None:
    if source == "codex" or _looks_like_non_correction(record) or not _positive_failure_evidence(record):
        return None
    texts = list(_candidate_texts(record))
    if not texts:
        return None
    explicit = _first(
        record, ("failure_kind", "failureKind", "classification", "category", "kind"))
    raw_session = _raw_session(record, context, allow_id=True)
    if raw_session is _cm.INVALID_SESSION:
        return None
    raw_session = raw_session or path_hint
    return _event_record(classify_kind(texts, explicit), source, raw_session,
                         _explicit_critical(record), _explicit_bool(record, "regression"))


def _session_meta_session(record: dict[str, Any]) -> str | None:
    return _cm.session_meta_session(record, SESSION_KEYS, SESSION_CONTAINERS)


def _flush_calls(calls, collected):
    for slot in calls.values():
        if slot[3] is not None:
            collected.append((slot[4], {field: slot[3][field] for field in FIELDS}))
    calls.clear()


def collect_records(records: Iterable[dict[str, Any]], *, path_hint: str = "") -> list[dict[str, Any]]:
    collected: list[tuple[int, dict[str, Any]]] = []
    context: str | None = None
    calls: dict[tuple[str, str], list[Any]] = {}
    for order, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        record = _cm.normalize_json_value(record)
        if "type" in record and not isinstance(record.get("type"), str):
            continue
        event_type = _cm.lower_text(record.get("type"))
        if event_type in {"session_meta", "thread.started"}:
            session = (_session_meta_session(record) if event_type == "session_meta"
                       else _raw_session(record, None, allow_id=False))
            if session is _cm.INVALID_SESSION:
                session = None
            _flush_calls(calls, collected)
            context = session or None
            continue
        if event_type == "response_item":
            _response_item_event(record, context, order, calls)
            continue
        record_source = infer_source(record, path_hint)
        if record_source == "codex":
            top_session = _raw_session(record, None, allow_id=False)
            if top_session is _cm.INVALID_SESSION:
                continue
            if top_session:
                context = top_session
            event = _codex_failure(record, path_hint, context)
        else:
            event = _correction_failure(record, record_source, path_hint, context)
        if event is not None:
            collected.append((order, {field: event[field] for field in FIELDS}))
    _flush_calls(calls, collected)
    return [event for _, event in sorted(collected, key=lambda item: item[0])]


def collect_text(text: str, *, path_hint: str = "") -> list[dict[str, Any]]:
    return collect_records(_parse_text(text), path_hint=path_hint)


def _read_input(path: str | Path) -> str:
    if str(path) == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        data = stream.read()
        text = (data.decode("utf-8-sig", errors="replace")
                if isinstance(data, bytes) else data)
    else:
        text = Path(path).read_bytes().decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def collect_file(path: str | Path) -> list[dict[str, Any]]:
    if str(path) == "-":
        return collect_text(_read_input(path), path_hint="stdin")
    source = Path(path)
    return collect_text(_read_input(source), path_hint=source.name)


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
