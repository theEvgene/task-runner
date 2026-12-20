"""Bounded local t-gitlab MR diff reads for epic batch."""

from __future__ import annotations

from typing import Any

from . import EXIT_OK, MAX_EXCERPT_CHARS
from .adapters import (
    AdapterClient,
    failure_from_result,
    is_dto_change,
    is_openapi_change,
)
from .budget import clip_text


def _change_kind(item: dict[str, Any]) -> str:
    if item.get("new_file"):
        return "added"
    if item.get("deleted_file"):
        return "deleted"
    if item.get("renamed_file"):
        return "renamed"
    return "modified"


def _append_excerpt(entry: dict[str, Any], diff_text: str) -> None:
    if not diff_text:
        return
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
) -> None:
    key = f"{url}#{path}"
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
            "openapi": is_openapi_change(path, diff_text),
            "dto": is_dto_change(path, diff_text),
            "address": dict(address),
        }
        _append_excerpt(entry, diff_text)
        files_details[key] = entry
        if path not in paths_for_mr:
            paths_for_mr.append(path)
    else:
        _append_excerpt(files_details[key], diff_text)
        if path not in paths_for_mr:
            paths_for_mr.append(path)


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
                "message": message,
            },
        }

    chunks = payload.get("chunks") if isinstance(payload.get("chunks"), dict) else {}
    handle = chunks.get("handle") if isinstance(chunks.get("handle"), str) else None
    total_chunks = chunks.get("total_chunks")
    if isinstance(total_chunks, bool) or not isinstance(total_chunks, int) or total_chunks < 0:
        total_chunks = 0
    diff_address: dict[str, Any] = {}
    if handle:
        diff_address["handle"] = handle
        diff_address["total_chunks"] = total_chunks
        if isinstance(chunks.get("chunk_bytes"), int):
            diff_address["chunk_bytes"] = chunks["chunk_bytes"]
        if isinstance(chunks.get("chunk_dir"), str):
            diff_address["chunk_dir"] = chunks["chunk_dir"]
        diff_address["read_chunks"] = 0

    paths_for_mr: list[str] = []
    chunk_limit_hit = False
    chunk_read_error = False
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
                chunk_read_error = True
                break
            chunk_payload = chunk_res.payload if isinstance(chunk_res.payload, dict) else None
            if chunk_payload is None:
                failures.append(
                    {
                        "stage": "t-gitlab.read-chunk",
                        "target": f"{url}#chunk={index}",
                        "code": "invalid_chunk_payload",
                        "exit_code": chunk_res.exit_code,
                        "message": "read-chunk returned no JSON object",
                    }
                )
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
            if isinstance(chunks.get("chunk_dir"), str):
                address["chunk_dir"] = chunks["chunk_dir"]
            for item in data:
                if not isinstance(item, dict):
                    continue
                if "_oversized_json_part" in item:
                    continue
                path = item.get("new_path") or item.get("old_path")
                if not isinstance(path, str) or not path:
                    continue
                diff_text = item.get("diff") if isinstance(item.get("diff"), str) else ""
                if not (is_openapi_change(path, diff_text) or is_dto_change(path, diff_text)):
                    continue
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
    elif not handle:
        preview = payload.get("files")
        if isinstance(preview, list):
            for item in preview:
                if not isinstance(item, dict):
                    continue
                path = item.get("new_path") or item.get("old_path")
                if not isinstance(path, str) or not path:
                    continue
                if not (is_openapi_change(path, "") or is_dto_change(path, "")):
                    continue
                diff_text = item.get("diff") if isinstance(item.get("diff"), str) else ""
                _record_relevant_file(
                    url=url,
                    path=path,
                    item=item,
                    diff_text=diff_text,
                    address={"handle": None, "chunk": None, "total_chunks": total_chunks},
                    files_details=files_details,
                    max_files=max_files,
                    paths_for_mr=paths_for_mr,
                    counter=counter,
                    truncations=truncations,
                )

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
    if diff_failure:
        mr_entry["error"] = {"code": diff_failure["code"], "message": diff_failure["message"]}
        if "recovery" in diff_failure:
            mr_entry["recovery"] = diff_failure["recovery"]
    return mr_entry
