"""Read operations for t-gitlab: discussions, diff, and read-chunk."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .chunks import read_chunk as _read_chunk, write_chunks
from .diff_parser import summarize_diff_item
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    redact_secrets,
)

DISCUSSION_PREVIEW_LIMIT = 5
DIFF_PREVIEW_LIMIT = 15


def _note_summary(note: dict[str, Any]) -> dict[str, Any]:
    author = note.get("author") if isinstance(note.get("author"), dict) else {}
    pos = note.get("position") if isinstance(note.get("position"), dict) else None
    entry: dict[str, Any] = {
        "id": note.get("id"),
        "author": author.get("username") or author.get("name") or "unknown",
        "author_bot": bool(author.get("bot", False)),
        "system": bool(note.get("system", False)),
        "resolvable": bool(note.get("resolvable", False)),
        "resolved": note.get("resolved"),
        "created_at": note.get("created_at"),
        "body": redact_secrets(str(note.get("body") or "")),
    }
    if pos:
        entry["position"] = {
            "new_path": pos.get("new_path"),
            "old_path": pos.get("old_path"),
            "new_line": pos.get("new_line"),
            "old_line": pos.get("old_line"),
        }
    return entry


def _is_discussion_unresolved(notes: list[dict[str, Any]]) -> bool:
    return any(bool(n.get("resolvable")) and n.get("resolved") is False for n in notes)


def read_discussions(
    client: GitLabClient,
    *,
    mr_url: str,
    unresolved_only: bool = False,
    include_system: bool = False,
    chunk_dir: str | Path | None = None,
    handle_prefix: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Fetch full paginated MR discussions (humans + bots), optional unresolved/system filters."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
    raw_discussions = paged["items"]
    completeness = paged["completeness"]

    formatted: list[dict[str, Any]] = []
    unresolved_count = 0
    for disc in raw_discussions:
        notes_raw = [n for n in (disc.get("notes") or []) if isinstance(n, dict)]
        filtered_notes = notes_raw if include_system else [n for n in notes_raw if not bool(n.get("system", False))]
        if not filtered_notes:
            continue
        is_unresolved = _is_discussion_unresolved(filtered_notes)
        if is_unresolved:
            unresolved_count += 1
        if unresolved_only and not is_unresolved:
            continue
        notes = [_note_summary(n) for n in filtered_notes]
        formatted.append(
            {"id": str(disc.get("id") or ""), "individual_note": bool(disc.get("individual_note", False)), "unresolved": is_unresolved, "note_count": len(notes), "notes": notes}
        )

    chunks_info = write_chunks(
        kind="discussions",
        payload=formatted,
        chunk_dir=chunk_dir,
        handle=f"disc-{handle_prefix}" if handle_prefix else None,
        metadata={"mr_url": canonical, "unresolved_only": unresolved_only, "include_system": include_system},
    )

    first_unresolved = next((d["id"] for d in formatted if d["unresolved"] and d["id"]), None)
    first_any = next((d["id"] for d in formatted if d["id"]), None)
    target_disc_id = first_unresolved or first_any

    next_candidates: list[dict[str, Any]] = []
    if chunks_info["total_chunks"] > 1 or len(formatted) > DISCUSSION_PREVIEW_LIMIT:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {chunks_info['handle']} --chunk 1", "reason": "Read full paginated discussions chunk by chunk", "args": {"handle": chunks_info["handle"], "chunk": 1}})
    if target_disc_id:
        next_candidates.append({"kind": "reply", "command": f"t-gitlab reply --url {canonical} --discussion-id {target_disc_id} --body <reply>", "reason": "Reply to open discussion thread", "args": {"url": canonical, "discussion_id": target_disc_id}})
    if first_unresolved:
        next_candidates.append({"kind": "resolve", "command": f"t-gitlab resolve --url {canonical} --discussion-id {first_unresolved} --resolved", "reason": "Resolve an unresolved discussion", "args": {"url": canonical, "discussion_id": first_unresolved, "resolved": True}})

    exit_code = EXIT_OK if completeness["comprehensive"] else EXIT_INCOMPLETE
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": completeness["comprehensive"],
        "command": "discussions",
        "mr_url": canonical,
        "summary": {
            "total_discussions": len(formatted),
            "unresolved_discussions": unresolved_count,
            "total_notes": sum(d["note_count"] for d in formatted),
            "preview_count": min(len(formatted), DISCUSSION_PREVIEW_LIMIT),
            "omitted_from_preview": max(0, len(formatted) - DISCUSSION_PREVIEW_LIMIT),
            "unresolved_only": unresolved_only,
            "include_system": include_system,
        },
        "discussions": formatted[:DISCUSSION_PREVIEW_LIMIT],
        "completeness": completeness,
        "chunks": chunks_info,
        "next_actions": build_next_actions(next_candidates),
    }
    if not completeness["comprehensive"]:
        payload["error"] = {"code": "incomplete_pagination", "message": "Discussion pagination did not complete within bounds", "hint": "Inspect completeness.reasons", "details": completeness}
    return payload, exit_code


def read_diff(
    client: GitLabClient,
    *,
    mr_url: str,
    chunk_dir: str | Path | None = None,
    handle_prefix: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Fetch full paginated MR diff with explicit server limit/overflow checks and chunk handle."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} unavailable", exit_code=EXIT_BLOCKED)
    sha = str(mr["sha"]).lower()
    diff_refs = mr.get("diff_refs") or {}

    versions_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/versions")
    diffs_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/diffs?unidiff=true")
    completeness = dict(diffs_paged["completeness"])
    reasons = list(completeness.get("reasons") or [])
    collapsed_files: list[str] = []

    if versions_paged["items"]:
        latest_ver = max(versions_paged["items"], key=lambda v: int(v.get("id") or 0))
        if latest_ver.get("overflow") or latest_ver.get("without_files") or latest_ver.get("timeout"):
            completeness["comprehensive"] = False
            completeness["server_limits_hit"] = True
            reasons.append("gitlab_diff_version_overflow_or_timeout")

    items = [
        {**item, "diff": redact_secrets(str(item.get("diff") or ""))}
        if isinstance(item, dict) and isinstance(item.get("diff"), str)
        else item
        for item in diffs_paged["items"]
    ]
    for item in items:
        if bool(item.get("collapsed")) or bool(item.get("too_large")):
            collapsed_files.append(str(item.get("new_path") or item.get("old_path") or "unknown"))
    if collapsed_files:
        completeness["comprehensive"] = False
        completeness["server_limits_hit"] = True
        reasons.append("gitlab_diff_collapsed_or_too_large_files")
    completeness["reasons"] = reasons
    completeness["collapsed_files"] = collapsed_files

    summaries = [summarize_diff_item(d) for d in items]
    chunks_info = write_chunks(kind="diff", payload=items, chunk_dir=chunk_dir, handle=f"diff-{handle_prefix}" if handle_prefix else None, metadata={"mr_url": canonical, "sha": sha, "diff_refs": diff_refs})

    next_candidates: list[dict[str, Any]] = []
    if chunks_info["total_chunks"] > 0:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {chunks_info['handle']} --chunk 1", "reason": "Read full unidiff file hunks chunk by chunk", "args": {"handle": chunks_info["handle"], "chunk": 1}})
    if summaries:
        first_file = next((s["new_path"] for s in summaries if not s["deleted_file"] and s["new_path"]), None)
        if first_file:
            next_candidates.append({"kind": "comment_line", "command": f"t-gitlab comment-line --url {canonical} --path {first_file} --new-line <line> --expected-sha {sha} --body <comment>", "reason": "Add inline review comment on an added or context line", "args": {"url": canonical, "path": first_file, "expected_sha": sha}})
    next_candidates.append({"kind": "approve", "command": f"t-gitlab approve --url {canonical} --expected-sha {sha}", "reason": "Approve MR at this reviewed head SHA", "args": {"url": canonical, "expected_sha": sha}})

    exit_code = EXIT_OK if completeness["comprehensive"] else EXIT_INCOMPLETE
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": completeness["comprehensive"],
        "command": "diff",
        "mr_url": canonical,
        "sha": sha,
        "diff_refs": diff_refs,
        "summary": {"total_files": len(summaries), "total_added_lines": sum(s["added_lines"] for s in summaries), "total_removed_lines": sum(s["removed_lines"] for s in summaries), "collapsed_count": len(collapsed_files)},
        "files": summaries[:DIFF_PREVIEW_LIMIT],
        "completeness": completeness,
        "chunks": chunks_info,
        "next_actions": build_next_actions(next_candidates),
    }
    if not completeness["comprehensive"]:
        payload["error"] = {"code": "incomplete_diff", "message": "MR diff hit pagination or GitLab server diff limits", "hint": "Inspect completeness.collapsed_files and completeness.reasons", "details": completeness}
    return payload, exit_code


def read_chunk_cmd(*, handle: str, chunk: int, chunk_dir: str | Path | None = None) -> tuple[dict[str, Any], int]:
    result = _read_chunk(handle, chunk, chunk_dir=chunk_dir)
    next_candidates: list[dict[str, Any]] = []
    if result["has_more"] and result["next_chunk"] is not None:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {result['handle']} --chunk {result['next_chunk']}", "reason": "Read next chunk", "args": {"handle": result["handle"], "chunk": result["next_chunk"]}})
    if not result.get("kind"):
        raise TGitlabError("chunk_malformed", "Chunk file is missing payload kind", exit_code=EXIT_INVALID)
    return {"schema": SCHEMA_VERSION, "ok": True, "command": "read-chunk", **result, "next_actions": build_next_actions(next_candidates)}, EXIT_OK
