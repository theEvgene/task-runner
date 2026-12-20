"""Bounded local t-gitlab MR diff reads for epic batch."""

from __future__ import annotations

import os
from typing import Any

from . import EXIT_OK, MAX_EXCERPT_CHARS
from .adapters import (
    AdapterClient,
    failure_from_result,
    is_dto_change,
    is_openapi_change,
)
from .budget import clip_text, redact_secrets


def _change_kind(item: dict[str, Any]) -> str:
    if item.get("new_file"):
        return "added"
    if item.get("deleted_file"):
        return "deleted"
    if item.get("renamed_file"):
        return "renamed"
    return "modified"


def _chunked_coords(item: dict[str, Any]) -> tuple[int, int] | None:
    """Return (part, total) for real t-gitlab oversized-file continuation parts."""
    part = item.get("chunked_part")
    total = item.get("chunked_total_parts")
    if isinstance(part, bool) or not isinstance(part, int) or part < 1:
        return None
    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
        return None
    return part, total


def _usable_chunk_dir(raw: Any) -> str | None:
    """t-gitlab chunks.chunk_dir is the handle directory; read-chunk expects its parent."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.rstrip("/\\")
    if not cleaned:
        return None
    parent = os.path.dirname(cleaned)
    return parent or None


def _file_flags(
    item: dict[str, Any], path: str, diff_text: str
) -> tuple[bool, bool]:
    openapi = False
    dto = False
    for candidate in (path, item.get("old_path"), item.get("new_path")):
        if not isinstance(candidate, str) or not candidate:
            continue
        openapi = openapi or is_openapi_change(candidate, diff_text)
        dto = dto or is_dto_change(candidate, diff_text)
    return openapi, dto


def _append_excerpt(entry: dict[str, Any], diff_text: str) -> None:
    if not diff_text:
        return
    # Redact before clipping so a secret cut at the excerpt boundary cannot
    # leave an unmatched partial token in the output.
    diff_text = redact_secrets(diff_text)
    current = entry.get("excerpt") if isinstance(entry.get("excerpt"), str) else ""
    remaining = MAX_EXCERPT_CHARS - len(current)
    if remaining <= 0:
        entry["excerpt_truncated"] = True
        return
    piece = clip_text(diff_text, remaining)
    entry["excerpt"] = (current + ("\n" if current else "") + piece) if current else piece
    if len(diff_text) > len(piece):
        entry["excerpt_truncated"] = True


def _record_relevant_file(
    *,
    url: str,
    path: str,
    item: dict[str, Any],
    diff_text: str,
    address: dict[str, Any],
    files_details: dict[str, Any],
    max_files: int,
    paths_for_mr: list[str],
    counter: dict[str, int],
    truncations: list[dict[str, Any]],
    flags: tuple[bool, bool] | None = None,
) -> None:
    key = f"{url}#{path}"
    openapi, dto = flags if flags is not None else _file_flags(item, path, diff_text)
    if key not in files_details:
        if len(files_details) >= max_files:
            if not counter.get("files_omitted_event"):
                truncations.append(
                    {
                        "reason": "max_files_exceeded",
                        "limit": max_files,
                    }
                )
                counter["files_omitted_event"] = 1
            counter["files_omitted"] = counter.get("files_omitted", 0) + 1
            return
        entry: dict[str, Any] = {
            "mr_url": url,
            "path": path,
            "old_path": item.get("old_path") if isinstance(item.get("old_path"), str) else None,
            "new_path": item.get("new_path") if isinstance(item.get("new_path"), str) else None,
            "change": _change_kind(item),
            "openapi": openapi,
            "dto": dto,
            "address": dict(address),
        }
        _append_excerpt(entry, diff_text)
        files_details[key] = entry
        if path not in paths_for_mr:
            paths_for_mr.append(path)
    else:
        entry = files_details[key]
        entry["openapi"] = bool(entry.get("openapi")) or openapi
        entry["dto"] = bool(entry.get("dto")) or dto
        _append_excerpt(entry, diff_text)
        if path not in paths_for_mr:
            paths_for_mr.append(path)


def _chunk_identity_mismatch(
    chunk_payload: dict[str, Any],
    *,
    handle: str,
    index: int,
    total_chunks: int,
    diff_payload: dict[str, Any],
    url: str,
) -> str | None:
    """Bind a real read-chunk response to the diff identity that requested it."""
    if chunk_payload.get("handle") != handle:
        return "handle"
    if chunk_payload.get("kind") != "diff":
        return "kind"
    chunk_index = chunk_payload.get("chunk")
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index != index:
        return "chunk"
    advertised_total = chunk_payload.get("total_chunks")
    if (
        isinstance(advertised_total, bool)
        or not isinstance(advertised_total, int)
        or advertised_total != total_chunks
    ):
        return "total_chunks"
    metadata = chunk_payload.get("metadata")
    if not isinstance(metadata, dict) or not metadata:
        return None
    expected_url = (
        diff_payload.get("mr_url")
        if isinstance(diff_payload.get("mr_url"), str)
        else url
    )
    meta_url = metadata.get("mr_url")
    if isinstance(meta_url, str) and meta_url != expected_url:
        return "metadata.mr_url"
    expected_sha = (
        diff_payload.get("sha") if isinstance(diff_payload.get("sha"), str) else None
    )
    meta_sha = metadata.get("sha")
    if (
        isinstance(meta_sha, str)
        and expected_sha
        and meta_sha.lower() != expected_sha.lower()
    ):
        return "metadata.sha"
    completeness = (
        diff_payload.get("completeness")
        if isinstance(diff_payload.get("completeness"), dict)
        else {}
    )
    meta_pinned = metadata.get("pinned")
    payload_pinned = completeness.get("pinned")
    if (
        isinstance(meta_pinned, bool)
        and isinstance(payload_pinned, bool)
        and meta_pinned != payload_pinned
    ):
        return "metadata.pinned"
    meta_refs = metadata.get("diff_refs")
    diff_refs = diff_payload.get("diff_refs")
    if isinstance(meta_refs, dict) and isinstance(diff_refs, dict):
        for name in ("base_sha", "start_sha", "head_sha"):
            meta_value = meta_refs.get(name)
            diff_value = diff_refs.get(name)
            if (
                isinstance(meta_value, str)
                and isinstance(diff_value, str)
                and meta_value.lower() != diff_value.lower()
            ):
                return f"metadata.diff_refs.{name}"
    return None


def process_mr(
    client: AdapterClient,
    url: str,
    *,
    max_diff_chunks: int,
    max_files: int,
    files_details: dict[str, Any],
    failures: list[dict[str, Any]],
    truncations: list[dict[str, Any]],
    counter: dict[str, int],
) -> dict[str, Any]:
    failures_before = len(failures)
    truncations_before = len(truncations)
    files_omitted_before = counter.get("files_omitted", 0)
    result = client.gitlab(["diff", "--url", url])
    diff_failure = failure_from_result(result, stage="t-gitlab.diff", target=url)
    if diff_failure:
        failures.append(diff_failure)
    payload = result.payload if isinstance(result.payload, dict) else None
    if payload is None:
        message = diff_failure["message"] if diff_failure else "t-gitlab diff returned no JSON"
        return {
            "url": url,
            "ok": False,
            "error": {
                "code": diff_failure["code"] if diff_failure else "invalid_diff_output",
                "message": redact_secrets(message),
            },
        }

    chunks = payload.get("chunks") if isinstance(payload.get("chunks"), dict) else {}
    handle = chunks.get("handle") if isinstance(chunks.get("handle"), str) else None
    total_chunks = chunks.get("total_chunks")
    if isinstance(total_chunks, bool) or not isinstance(total_chunks, int) or total_chunks < 0:
        total_chunks = 0
    usable_chunk_dir = _usable_chunk_dir(chunks.get("chunk_dir"))
    diff_address: dict[str, Any] = {}
    if handle:
        diff_address["handle"] = handle
        diff_address["total_chunks"] = total_chunks
        if isinstance(chunks.get("chunk_bytes"), int):
            diff_address["chunk_bytes"] = chunks["chunk_bytes"]
        if usable_chunk_dir:
            diff_address["chunk_dir"] = usable_chunk_dir
        diff_address["read_chunks"] = 0

    paths_for_mr: list[str] = []
    chunk_limit_hit = False
    chunk_read_error = False
    chunk_error: dict[str, Any] | None = None
    pending_chunked: dict[str, dict[str, Any]] = {}
    chunked_stats: dict[str, dict[str, Any]] = {}

    def record_item(item: dict[str, Any], address: dict[str, Any]) -> None:
        path = item.get("new_path") or item.get("old_path")
        if not isinstance(path, str) or not path:
            return
        diff_text = item.get("diff") if isinstance(item.get("diff"), str) else ""
        coords = _chunked_coords(item)
        key = f"{url}#{path}"
        if coords is not None:
            part, total = coords
            if key in files_details:
                stats = chunked_stats.setdefault(
                    path, {"seen": set(), "total": total}
                )
                if part in stats["seen"]:
                    return
                stats["seen"].add(part)
                stats["total"] = max(int(stats["total"]), total)
                _record_relevant_file(
                    url=url,
                    path=path,
                    item=item,
                    diff_text=diff_text,
                    address=address,
                    files_details=files_details,
                    max_files=max_files,
                    paths_for_mr=paths_for_mr,
                    counter=counter,
                    truncations=truncations,
                )
                return
            state = pending_chunked.get(path)
            if state is None:
                state = {"parts": {}, "total": total}
                pending_chunked[path] = state
            state["parts"][part] = (item, address)
            state["total"] = max(int(state["total"]), total)
            ordered = [state["parts"][i] for i in sorted(state["parts"])]
            joined_diff = "".join(
                str(part_item.get("diff") or "") for part_item, _ in ordered
            )
            first_item = ordered[0][0]
            flags = _file_flags(first_item, path, joined_diff)
            if not any(flags):
                return
            pending_chunked.pop(path, None)
            stats = {"seen": set(), "total": int(state["total"])}
            chunked_stats[path] = stats
            for part_index, (part_item, part_address) in sorted(state["parts"].items()):
                stats["seen"].add(part_index)
                _record_relevant_file(
                    url=url,
                    path=path,
                    item=part_item,
                    diff_text=str(part_item.get("diff") or "")
                    if isinstance(part_item.get("diff"), str)
                    else "",
                    address=part_address,
                    files_details=files_details,
                    max_files=max_files,
                    paths_for_mr=paths_for_mr,
                    counter=counter,
                    truncations=truncations,
                    flags=flags,
                )
            return
        flags = _file_flags(item, path, diff_text)
        if not any(flags):
            return
        _record_relevant_file(
            url=url,
            path=path,
            item=item,
            diff_text=diff_text,
            address=address,
            files_details=files_details,
            max_files=max_files,
            paths_for_mr=paths_for_mr,
            counter=counter,
            truncations=truncations,
            flags=flags,
        )

    if handle and total_chunks > 0:
        limit = min(total_chunks, max_diff_chunks)
        if total_chunks > limit:
            chunk_limit_hit = True
            truncations.append(
                {
                    "reason": "max_diff_chunks_exceeded",
                    "target": url,
                    "limit": max_diff_chunks,
                    "total_chunks": total_chunks,
                }
            )
        for index in range(1, limit + 1):
            chunk_res = client.gitlab(
                ["read-chunk", "--handle", handle, "--chunk", str(index)]
            )
            chunk_failure = failure_from_result(
                chunk_res,
                stage="t-gitlab.read-chunk",
                target=f"{url}#chunk={index}",
            )
            if chunk_failure:
                failures.append(chunk_failure)
                if chunk_error is None:
                    chunk_error = chunk_failure
                chunk_read_error = True
                break
            chunk_payload = chunk_res.payload if isinstance(chunk_res.payload, dict) else None
            if chunk_payload is None:
                failure = {
                    "stage": "t-gitlab.read-chunk",
                    "target": f"{url}#chunk={index}",
                    "code": "invalid_chunk_payload",
                    "exit_code": chunk_res.exit_code,
                    "message": "read-chunk returned no JSON object",
                }
                failures.append(failure)
                if chunk_error is None:
                    chunk_error = failure
                chunk_read_error = True
                break
            identity_reason = _chunk_identity_mismatch(
                chunk_payload,
                handle=handle,
                index=index,
                total_chunks=total_chunks,
                diff_payload=payload,
                url=url,
            )
            if identity_reason:
                failure = {
                    "stage": "t-gitlab.read-chunk",
                    "target": f"{url}#chunk={index}",
                    "code": "chunk_identity_mismatch",
                    "exit_code": chunk_res.exit_code,
                    "message": (
                        "read-chunk payload does not match the requested diff "
                        f"({identity_reason})"
                    ),
                }
                failures.append(failure)
                if chunk_error is None:
                    chunk_error = failure
                chunk_read_error = True
                break
            diff_address["read_chunks"] = index
            data = chunk_payload.get("data")
            if not isinstance(data, list):
                continue
            address = {
                "handle": handle,
                "chunk": index,
                "total_chunks": total_chunks,
            }
            if usable_chunk_dir:
                address["chunk_dir"] = usable_chunk_dir
            for item in data:
                if not isinstance(item, dict):
                    continue
                if "_oversized_json_part" in item:
                    continue
                if item.get("positions_part") is not None:
                    continue
                record_item(item, address)
    elif not handle or total_chunks == 0:
        preview = payload.get("files")
        if isinstance(preview, list):
            fallback_address = {
                "handle": None,
                "chunk": None,
                "total_chunks": total_chunks,
            }
            for item in preview:
                if not isinstance(item, dict):
                    continue
                path = item.get("new_path") or item.get("old_path")
                if not isinstance(path, str) or not path:
                    continue
                diff_text = item.get("diff") if isinstance(item.get("diff"), str) else ""
                flags = _file_flags(item, path, diff_text)
                if not any(flags):
                    continue
                _record_relevant_file(
                    url=url,
                    path=path,
                    item=item,
                    diff_text=diff_text,
                    address=fallback_address,
                    files_details=files_details,
                    max_files=max_files,
                    paths_for_mr=paths_for_mr,
                    counter=counter,
                    truncations=truncations,
                    flags=flags,
                )

    for path, stats in chunked_stats.items():
        entry = files_details.get(f"{url}#{path}")
        if not isinstance(entry, dict):
            continue
        total = int(stats.get("total") or 0)
        seen = stats.get("seen") if isinstance(stats.get("seen"), set) else set()
        if total > 0 and seen != set(range(1, total + 1)):
            entry["excerpt_truncated"] = True

    summary_obj = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    compact_summary = {
        k: summary_obj[k]
        for k in ("total_files", "total_added_lines", "total_removed_lines", "collapsed_count")
        if isinstance(summary_obj.get(k), int) and not isinstance(summary_obj.get(k), bool)
    }
    completeness = payload.get("completeness") if isinstance(payload.get("completeness"), dict) else {}
    compact_completeness: dict[str, Any] = {}
    if completeness:
        compact_completeness["comprehensive"] = bool(completeness.get("comprehensive"))
        for key in ("pinned", "revision_changed", "server_limits_hit", "collapsed_files_count"):
            if isinstance(completeness.get(key), (bool, int)):
                compact_completeness[key] = completeness[key]
        reasons = completeness.get("reasons")
        if isinstance(reasons, list) and reasons:
            compact_completeness["reasons"] = [clip_text(str(r), 120) for r in reasons[:5]]
    sha = payload.get("sha") if isinstance(payload.get("sha"), str) else None
    mr_ok = (
        len(failures) == failures_before
        and len(truncations) == truncations_before
        and counter.get("files_omitted", 0) == files_omitted_before
        and result.exit_code == EXIT_OK
        and payload.get("ok") is not False
        and not chunk_limit_hit
        and not chunk_read_error
    )
    mr_entry: dict[str, Any] = {
        "url": url,
        "ok": mr_ok,
        "sha": sha,
        "summary": compact_summary,
        "completeness": compact_completeness,
        "diff_address": diff_address,
        "openapi_dto_files": paths_for_mr[:20],
        "openapi_dto_files_count": len(paths_for_mr),
    }
    primary_error = diff_failure or chunk_error
    if primary_error:
        mr_entry["error"] = {
            "code": primary_error.get("code"),
            "message": redact_secrets(str(primary_error.get("message") or "")),
        }
        if isinstance(primary_error.get("recovery"), dict):
            mr_entry["recovery"] = primary_error["recovery"]
    return mr_entry
