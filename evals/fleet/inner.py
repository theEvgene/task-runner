"""Project failed Codex item_completed events into sanitized collect rows.

The CLI reads Codex rollout JSONL (or JSON array) files and emits only records
with the fixed ``collect.FIELDS`` shape.  It handles self-contained
``event_msg`` ``item_completed`` payloads whose item is a ``CommandExecution``
with a nonzero ``exit_code`` or a failed ``McpToolCall``.  No outer join with
other rollout events is performed, and raw item text never reaches the output.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Iterable

import collect
import command_match as _cm

_CONFLICT = object()
_FAILURE_STATUSES = frozenset(
    collect._normalize_label(value) for value in collect._FAILURE_STATUSES)


def _payload_thread_id(payload: dict[str, Any]) -> Any:
    value = payload.get("thread_id")
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return _cm.INVALID_SESSION
    return value.strip() or None


def _canonical_item(item: dict[str, Any]) -> str | None:
    try:
        return json.dumps(item, sort_keys=True, ensure_ascii=True,
                          separators=(",", ":"), allow_nan=False)
    except _cm.JSON_ERRORS:
        return None


def _dedup_signature(item: dict[str, Any],
                     projected: dict[str, Any] | None) -> tuple[str, str | None] | None:
    canonical = _canonical_item(item)
    if canonical is None:
        return None
    if projected is None:
        return (canonical, None)
    output = _canonical_item(projected)
    return None if output is None else (canonical, output)


def _project_failure(record: dict[str, Any], payload: dict[str, Any],
                     item: dict[str, Any], session: str) -> dict[str, Any] | None:
    item_type = collect._normalize_item_type(item.get("type"))
    if item_type == "commandexecution":
        code = collect._exit_code(item)
        if code is None or code == 0:
            return None
    elif item_type == "mcptoolcall":
        status = collect._normalize_label(item.get("status"))
        if status not in _FAILURE_STATUSES:
            return None
    else:
        return None
    explicit = (
        collect._first(item, collect._KIND_KEYS)
        or collect._first(payload, collect._KIND_KEYS)
        or collect._first(record, collect._KIND_KEYS)
    )
    invocation = list(collect._invocation_texts(item))
    diagnostics = [
        text for value in collect._item_outputs(item)
        for text in collect._output_texts(value)]
    critical, regression = collect._event_flags(record, payload, item)
    return collect._event_record(
        collect.classify_parts(invocation, diagnostics, explicit),
        "codex", session, critical, regression)


class _Projector:
    def __init__(self) -> None:
        self.identities: dict[tuple[str, str], Any] = {}
        self.entries: list[tuple[tuple[str, str] | None, dict[str, Any]]] = []

    def add_records(self, records: Iterable[dict[str, Any]]) -> None:
        context: str | None = None
        for record in records:
            if not isinstance(record, dict):
                continue
            record = _cm.normalize_json_value(record)
            top_type = _cm.lower_text(record.get("type"))
            if top_type == "session_meta":
                context = collect._session_meta_session(record)
                continue
            if top_type == "thread.started":
                context = collect._raw_session(record, None, allow_id=False)
                if context is _cm.INVALID_SESSION:
                    context = None
                continue
            if top_type != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if _cm.lower_text(payload.get("type")) != "item_completed":
                continue
            item = payload.get("item")
            if not isinstance(item, dict):
                continue
            thread_id = _payload_thread_id(payload)
            if thread_id is _cm.INVALID_SESSION:
                continue
            session = thread_id or context
            if not session:
                continue
            projected = _project_failure(record, payload, item, session)
            item_id = item.get("id")
            key: tuple[str, str] | None = None
            if isinstance(item_id, str) and item_id.strip():
                key = (session, item_id.strip())
                signature = _dedup_signature(item, projected)
                if key not in self.identities:
                    self.identities[key] = signature
                elif self.identities[key] is not _CONFLICT and (
                        self.identities[key] is None or signature is None
                        or self.identities[key] != signature):
                    self.identities[key] = _CONFLICT
            if projected is not None:
                self.entries.append((key, projected))

    def finish(self) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        emitted: set[tuple[str, str]] = set()
        for key, row in self.entries:
            if key is not None:
                if self.identities.get(key) is _CONFLICT or key in emitted:
                    continue
                emitted.add(key)
            collected.append({field: row[field] for field in collect.FIELDS})
        return collected


def _read_records(path: str | Path) -> list[dict[str, Any]]:
    if str(path) == "-":
        return collect._parse_text(sys.stdin.read())
    source = Path(path)
    return collect._parse_text(
        source.read_text(encoding="utf-8-sig", errors="replace"))


def project_records(records: Iterable[dict[str, Any]], *, path_hint: str = "") -> list[dict[str, Any]]:
    projector = _Projector()
    projector.add_records(records)
    return projector.finish()


def project_text(text: str, *, path_hint: str = "") -> list[dict[str, Any]]:
    return project_records(collect._parse_text(text), path_hint=path_hint)


def project_files(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    projector = _Projector()
    for path in paths:
        projector.add_records(_read_records(path))
    return projector.finish()


def project_file(path: str | Path) -> list[dict[str, Any]]:
    return project_files([path])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Project sanitized Codex item_completed failures to JSON.")
    parser.add_argument("files", nargs="+", help="JSONL or JSON input files ('-' for stdin)")
    args = parser.parse_args(argv)
    try:
        events = project_files(args.files)
    except OSError as exc:
        print(f"cannot read input: {type(exc).__name__}", file=sys.stderr)
        return 2
    json.dump(events, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
