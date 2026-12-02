"""Chunked payload persistence and remote/local chunk reader for large outputs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from . import CHUNK_SCHEMA_VERSION, SCHEMA_VERSION
from .models import EXIT_INVALID, TGitlabError

HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
DEFAULT_CHUNK_BYTES = 16000


def operation_chunk_handle(kind: str, op_id: str) -> str:
    """Keep distinct operation IDs distinct on case-insensitive filesystems."""
    digest = hashlib.sha256(op_id.encode("utf-8")).hexdigest()
    return f"{kind}-{digest[:56]}"


def default_chunk_dir(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit)
    env_dir = os.environ.get("T_GITLAB_CHUNK_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".config" / "task-runner" / "t-gitlab-chunks"


def validate_handle(handle: str) -> str:
    cleaned = (handle or "").strip()
    if not HANDLE_RE.fullmatch(cleaned) or ".." in cleaned:
        raise TGitlabError("invalid_chunk_handle", f"Invalid chunk handle: {handle!r}", exit_code=EXIT_INVALID)
    return cleaned


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii"))


def _encoded_str_len(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=True)) - 2


def _split_discussion_item(item: dict[str, Any], max_bytes: int) -> list[dict[str, Any]] | None:
    shell = {**item, "notes": [], "chunked_part": 9999, "chunked_total_parts": 9999}
    if "latest_note" in shell:
        latest = shell["latest_note"]
        shell["latest_note"] = {**latest, "body": "", "body_truncated": bool(latest.get("body"))}
    disc_budget = max(256, max_bytes - _json_size([shell]) - 32)
    expanded_notes: list[Any] = []
    for note in item["notes"]:
        if _json_size([note]) <= disc_budget:
            expanded_notes.append(note)
            continue
        if isinstance(note, dict) and isinstance(note.get("body"), str) and note["body"]:
            note_shell = {**note, "body": "", "body_part": 9999, "body_total_parts": 9999}
            body_budget = max(128, disc_budget - _json_size([note_shell]) - 32)
            parts = _chunk_text(note["body"], body_budget)
            while (
                any(
                    _json_size([{**note, "body": p, "body_part": i, "body_total_parts": len(parts)}]) > disc_budget
                    for i, p in enumerate(parts, 1)
                )
                and body_budget > 64
            ):
                body_budget = max(64, body_budget // 2)
                parts = _chunk_text(note["body"], body_budget)
            total_parts = len(parts)
            expanded_notes.extend(
                {**note, "body": part, "body_part": idx, "body_total_parts": total_parts}
                for idx, part in enumerate(parts, 1)
            )
        else:
            expanded_notes.extend(_split_oversized_item(note, disc_budget))

    note_pages = _chunk_items(expanded_notes, disc_budget)
    total = len(note_pages)
    slices = [{**shell, "notes": note_slice, "chunked_part": idx, "chunked_total_parts": total} for idx, note_slice in enumerate(note_pages, 1)]
    if slices and all(_json_size([s]) <= max_bytes for s in slices):
        return slices
    return None


def _split_oversized_item(item: Any, max_bytes: int) -> list[Any]:
    if _json_size([item]) <= max_bytes:
        return [item]

    if isinstance(item, dict) and (
        (isinstance(item.get("diff"), str) and item["diff"])
        or (isinstance(item.get("inline_positions"), list) and item["inline_positions"])
    ):
        positions = list(item.get("inline_positions") or []) if isinstance(item.get("inline_positions"), list) else []
        base_item = {k: v for k, v in item.items() if k != "inline_positions"}
        out_entries: list[Any] = []
        if isinstance(base_item.get("diff"), str) and base_item["diff"]:
            if _json_size([base_item]) <= max_bytes:
                out_entries.append(base_item)
            else:
                shell = {**base_item, "diff": "", "chunked_part": 9999, "chunked_total_parts": 9999}
                overhead = _json_size([shell]) + 16
                budget = max(256, max_bytes - overhead)
                parts = _chunk_text(base_item["diff"], budget)
                while (
                    any(
                        _json_size([{**base_item, "diff": part, "chunked_part": idx, "chunked_total_parts": len(parts)}])
                        > max_bytes
                        for idx, part in enumerate(parts, 1)
                    )
                    and budget > 128
                ):
                    budget = max(128, budget // 2)
                    parts = _chunk_text(base_item["diff"], budget)
                total = len(parts)
                out_entries.extend(
                    {**base_item, "diff": part, "chunked_part": idx, "chunked_total_parts": total}
                    for idx, part in enumerate(parts, 1)
                )
        elif _json_size([base_item]) <= max_bytes:
            out_entries.append(base_item)

        if positions:
            pos_shell = {
                "old_path": item.get("old_path"),
                "new_path": item.get("new_path"),
                "inline_positions": [],
                "positions_part": 9999,
                "positions_total_parts": 9999,
            }
            pos_overhead = _json_size([pos_shell]) + 16
            pos_pages = _chunk_items(positions, max(256, max_bytes - pos_overhead))
            pos_total = len(pos_pages)
            for idx, pos_slice in enumerate(pos_pages, 1):
                out_entries.append(
                    {
                        "old_path": item.get("old_path"),
                        "new_path": item.get("new_path"),
                        "inline_positions": pos_slice,
                        "positions_part": idx,
                        "positions_total_parts": pos_total,
                    }
                )
        if out_entries and all(_json_size([e]) <= max_bytes for e in out_entries):
            return out_entries

    if isinstance(item, dict) and isinstance(item.get("notes"), list) and item["notes"]:
        disc_slices = _split_discussion_item(item, max_bytes)
        if disc_slices is not None:
            return disc_slices

    raw = json.dumps(item, ensure_ascii=True, separators=(",", ":"))
    shell_size = _json_size([{"_oversized_json_part": 9999, "_oversized_json_total_parts": 9999, "fragment": ""}]) + 16
    budget = max(128, max_bytes - shell_size)
    parts = _chunk_text(raw, budget)
    while (
        any(_json_size([{"_oversized_json_part": idx, "_oversized_json_total_parts": len(parts), "fragment": p}]) > max_bytes for idx, p in enumerate(parts, 1))
        and budget > 64
    ):
        budget = max(64, budget // 2)
        parts = _chunk_text(raw, budget)
    total = len(parts)
    return [{"_oversized_json_part": idx, "_oversized_json_total_parts": total, "fragment": part} for idx, part in enumerate(parts, 1)]


def _chunk_items(items: list[Any], max_bytes: int) -> list[list[Any]]:
    expanded: list[Any] = []
    for item in items:
        expanded.extend(_split_oversized_item(item, max_bytes))

    pages: list[list[Any]] = []
    current: list[Any] = []
    current_bytes = 2
    for item in expanded:
        encoded_len = _json_size(item) + (1 if current else 0)
        if current and current_bytes + encoded_len > max_bytes:
            pages.append(current)
            current = [item]
            current_bytes = 2 + _json_size(item)
        else:
            current.append(item)
            current_bytes += encoded_len
    if current or not pages:
        pages.append(current)
    return pages


def _chunk_text(text: str, max_bytes: int) -> list[str]:
    if not text:
        return [""]
    str_budget = max(16, int(max_bytes) - 2)
    lines = text.splitlines(keepends=True)
    pages: list[str] = []
    buf: list[str] = []
    buf_bytes = 0
    for line in lines:
        line_bytes = _encoded_str_len(line)
        if line_bytes > str_budget:
            if buf:
                pages.append("".join(buf))
                buf, buf_bytes = [], 0
            chunk_chars: list[str] = []
            chunk_bytes = 0
            for ch in line:
                ch_bytes = _encoded_str_len(ch)
                if chunk_chars and chunk_bytes + ch_bytes > str_budget:
                    pages.append("".join(chunk_chars))
                    chunk_chars = [ch]
                    chunk_bytes = ch_bytes
                else:
                    chunk_chars.append(ch)
                    chunk_bytes += ch_bytes
            if chunk_chars:
                buf = ["".join(chunk_chars)]
                buf_bytes = chunk_bytes
            continue
        if buf and buf_bytes + line_bytes > str_budget:
            pages.append("".join(buf))
            buf = [line]
            buf_bytes = line_bytes
        else:
            buf.append(line)
            buf_bytes += line_bytes
    if buf or not pages:
        pages.append("".join(buf))
    return pages


def _wire_data_budget(
    *,
    clean_handle: str,
    kind: str,
    is_str: bool,
    max_chunk_bytes: int,
    metadata: dict[str, Any] | None,
) -> int:
    empty_data: Any = "" if is_str else []
    read_env = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "read-chunk",
        "handle": clean_handle,
        "kind": kind,
        "chunk": 9999,
        "total_chunks": 9999,
        "has_more": True,
        "next_chunk": 9999,
        "data": empty_data,
        "metadata": dict(metadata or {}),
        "next_actions": [
            {
                "kind": "read_chunk",
                "command": f"t-gitlab read-chunk --handle {clean_handle} --chunk 9999",
                "reason": "Read next chunk",
                "args": {"handle": clean_handle, "chunk": 9999},
            }
        ],
    }
    disk_env = {
        "schema": CHUNK_SCHEMA_VERSION,
        "handle": clean_handle,
        "kind": kind,
        "chunk": 9999,
        "total_chunks": 9999,
        "data": empty_data,
    }
    overhead = max(_json_size(read_env), _json_size(disk_env)) + 32
    return max(256, int(max_chunk_bytes) - overhead)


def write_chunks(
    *,
    kind: str,
    payload: list[Any] | str,
    chunk_dir: str | Path | None = None,
    max_chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    handle: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist large list or text payloads bounded by ASCII wire size including envelope."""
    base_dir = default_chunk_dir(chunk_dir)
    clean_handle = validate_handle(handle or f"{kind}-{uuid.uuid4().hex[:12]}")
    target_dir = base_dir / clean_handle
    target_dir.mkdir(parents=True, exist_ok=True)
    data_budget = _wire_data_budget(
        clean_handle=clean_handle,
        kind=kind,
        is_str=isinstance(payload, str),
        max_chunk_bytes=max_chunk_bytes,
        metadata=metadata,
    )
    pages = _chunk_text(payload, data_budget) if isinstance(payload, str) else _chunk_items(payload, data_budget)
    total = len(pages)
    for idx, content in enumerate(pages, start=1):
        chunk_obj = {
            "schema": CHUNK_SCHEMA_VERSION,
            "handle": clean_handle,
            "kind": kind,
            "chunk": idx,
            "total_chunks": total,
            "data": content,
        }
        (target_dir / f"chunk-{idx:04d}.json").write_text(
            json.dumps(chunk_obj, ensure_ascii=True, separators=(",", ":")),
            encoding="utf-8",
        )
    manifest = {
        "schema": CHUNK_SCHEMA_VERSION,
        "handle": clean_handle,
        "kind": kind,
        "total_chunks": total,
        "chunk_bytes": max_chunk_bytes,
        "metadata": dict(metadata or {}),
        "digest": hashlib.sha256(
            json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest(),
    }
    (target_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "handle": clean_handle,
        "total_chunks": total,
        "chunk_bytes": max_chunk_bytes,
        "next_chunk": 1 if total > 0 else None,
        "chunk_dir": str(target_dir),
    }


def read_chunk(handle: str, chunk: int, *, chunk_dir: str | Path | None = None) -> dict[str, Any]:
    """Read a specific 1-based chunk for a handle."""
    clean_handle = validate_handle(handle)
    if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
        raise TGitlabError("invalid_chunk_index", "--chunk must be a positive integer >= 1", exit_code=EXIT_INVALID)
    target_dir = default_chunk_dir(chunk_dir) / clean_handle
    manifest_file = target_dir / "manifest.json"
    if not manifest_file.is_file():
        raise TGitlabError(
            "chunk_handle_not_found",
            f"No chunk manifest found for handle {clean_handle}",
            exit_code=EXIT_INVALID,
            hint="Verify --handle and --chunk-dir (or pass --queue to read from Lenovo)",
        )
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    total = int(manifest.get("total_chunks") or 0)
    if chunk > total:
        raise TGitlabError(
            "chunk_out_of_range",
            f"Requested chunk {chunk} exceeds total_chunks {total}",
            exit_code=EXIT_INVALID,
        )
    chunk_file = target_dir / f"chunk-{chunk:04d}.json"
    payload = json.loads(chunk_file.read_text(encoding="utf-8"))
    has_more = chunk < total
    return {
        "handle": clean_handle,
        "kind": payload.get("kind"),
        "chunk": chunk,
        "total_chunks": total,
        "has_more": has_more,
        "next_chunk": (chunk + 1) if has_more else None,
        "data": payload.get("data"),
        "metadata": manifest.get("metadata") or {},
    }


def bound_log_tail(lines: list[str], *, max_lines: int = 40, max_bytes: int = DEFAULT_CHUNK_BYTES) -> tuple[str, bool]:
    tail = lines[-max_lines:]
    truncated = len(tail) < len(lines)
    if not tail:
        return "", truncated
    kept: list[str] = []
    for line in reversed(tail):
        candidate = "\n".join([line, *kept])
        if _encoded_str_len(candidate) <= max_bytes:
            kept.insert(0, line)
            continue
        truncated = True
        if not kept:
            marker = "... [truncated] "
            budget = max(64, max_bytes - len(marker) - 16)
            lo, hi = 0, len(line)
            best = ""
            while lo <= hi:
                mid = (lo + hi) // 2
                piece = line[len(line) - mid :] if mid > 0 else ""
                if _encoded_str_len(marker + piece) <= max_bytes:
                    best = marker + piece
                    lo = mid + 1
                else:
                    hi = mid - 1
            kept.insert(0, best or marker[:budget])
        break
    return "\n".join(kept), truncated
