"""Read operations for t-gitlab: discussions, diff, and read-chunk."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .chunks import _json_size, read_chunk as _read_chunk, write_chunks
from .diff_parser import build_inline_positions, summarize_diff_item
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
DISCUSSION_PREVIEW_BYTE_BUDGET = 24000
DIFF_PREVIEW_LIMIT = 15
DIFF_COLLAPSED_PREVIEW_LIMIT = 50
_VERSION_LIMIT_STATES = frozenset({"overflow", "without_files", "timeout"})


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


def _is_discussion_resolved(notes: list[dict[str, Any]]) -> bool:
    resolvable = [n for n in notes if bool(n.get("resolvable"))]
    return bool(resolvable) and all(n.get("resolved") is True for n in resolvable)


def _fit_truncated_note(note: dict[str, Any], max_total_bytes: int, prefix: list[dict[str, Any]], shell: dict[str, Any]) -> dict[str, Any] | None:
    body = str(note.get("body") or "")
    suffix = "... [truncated]"
    hi = len(body)
    lo = 0
    best: dict[str, Any] | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = {**note, "body": f"{body[:mid]}{suffix}", "body_truncated": True}
        trial = [*prefix, {**shell, "notes": [*shell["notes"], cand]}]
        if _json_size(trial) <= max_total_bytes:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _bound_discussion_preview(discussions: list[dict[str, Any]], budget: int = DISCUSSION_PREVIEW_BYTE_BUDGET) -> tuple[list[dict[str, Any]], int, bool]:
    preview: list[dict[str, Any]] = []
    included_notes = 0
    truncated = len(discussions) > DISCUSSION_PREVIEW_LIMIT
    for disc in discussions[:DISCUSSION_PREVIEW_LIMIT]:
        shell: dict[str, Any] = {**disc, "notes": []}
        if _json_size([*preview, shell]) > budget:
            truncated = True
            break
        for note in disc.get("notes") or []:
            cand_thread = {**shell, "notes": [*shell["notes"], note]}
            if _json_size([*preview, cand_thread]) <= budget:
                shell["notes"].append(note)
                included_notes += 1
            else:
                truncated = True
                clipped = _fit_truncated_note(note, budget, preview, shell)
                if clipped is not None:
                    shell["notes"].append(clipped)
                    included_notes += 1
                break
        if shell["notes"]:
            preview.append(shell)
        if len(shell["notes"]) < len(disc.get("notes") or []):
            truncated = True
            break
    total_notes = sum(d["note_count"] for d in discussions)
    return preview, max(0, total_notes - included_notes), truncated


def summarize_discussion_threads(
    raw_discussions: list[dict[str, Any]],
    pagination_completeness: dict[str, Any],
) -> tuple[dict[str, Any], bool, list[str]]:
    """Compute compact unresolved resolvable-thread presence/count with zero note bodies."""
    extra_reasons: list[str] = []
    ambiguous = False
    unresolved_count = 0
    resolvable_count = 0

    for disc in raw_discussions:
        if not isinstance(disc, dict):
            ambiguous = True
            continue
        notes_raw = [n for n in (disc.get("notes") or []) if isinstance(n, dict)]
        resolvable = [n for n in notes_raw if bool(n.get("resolvable"))]
        if not resolvable:
            continue
        resolvable_count += 1
        states = [n.get("resolved") for n in resolvable]
        if any(type(st) is not bool for st in states):
            ambiguous = True
            continue
        if any(st is False for st in states):
            unresolved_count += 1

    if ambiguous:
        extra_reasons.append("non_boolean_resolved_state")
    complete = bool(pagination_completeness.get("comprehensive", False)) and not ambiguous
    if not complete:
        return (
            {
                "status": "unknown",
                "complete": False,
                "has_unresolved": None,
                "unresolved_count": None,
                "resolvable_count": None,
                "total_discussions_seen": len(raw_discussions),
            },
            False,
            extra_reasons,
        )
    return (
        {
            "status": "known",
            "complete": True,
            "has_unresolved": unresolved_count > 0,
            "unresolved_count": unresolved_count,
            "resolvable_count": resolvable_count,
            "total_discussions": len(raw_discussions),
        },
        True,
        extra_reasons,
    )


def _norm_diff_refs(refs: Any) -> dict[str, str]:
    if not isinstance(refs, dict):
        return {"base_sha": "", "start_sha": "", "head_sha": ""}
    return {k: str(refs.get(k) or "").lower() for k in ("base_sha", "start_sha", "head_sha")}


def _merge_sub_completeness(target: dict[str, Any], part: dict[str, Any], prefix: str) -> None:
    if not part.get("comprehensive", True):
        target["comprehensive"] = False
    if part.get("truncated"):
        target["truncated"] = True
    if part.get("server_limits_hit"):
        target["server_limits_hit"] = True
    reasons = target.setdefault("reasons", [])
    for r in part.get("reasons") or []:
        reasons.append(f"{prefix}:{r}")


def read_discussions(
    client: GitLabClient,
    *,
    mr_url: str,
    unresolved_only: bool = False,
    discussion_id: str | None = None,
    note_id: int | None = None,
    include_system: bool = False,
    chunk_dir: str | Path | None = None,
    handle_prefix: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Fetch full paginated MR discussions (humans + bots), optional unresolved/system filters."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    path = f"/projects/{proj}/merge_requests/{iid}/discussions"
    if discussion_id:
        raw = client.get(host, f"{path}/{discussion_id}")
        raw_discussions = [raw] if isinstance(raw, dict) else []
        completeness = {"comprehensive": isinstance(raw, dict), "truncated": False,
                        "server_limits_hit": False, "reasons": [] if isinstance(raw, dict) else ["malformed_discussion"]}
    else:
        paged = client.paginate(host, path)
        raw_discussions = paged["items"]
        completeness = paged["completeness"]
    if note_id is not None:
        raw_discussions = [d for d in raw_discussions if any(
            isinstance(n, dict) and isinstance(n.get("id"), int) and not isinstance(n.get("id"), bool)
            and n["id"] > 0 and n["id"] == note_id for n in (d.get("notes") or []))]

    formatted: list[dict[str, Any]] = []
    unresolved_count = 0
    resolved_ids: set[str] = set()
    for disc in raw_discussions:
        notes_raw = [n for n in (disc.get("notes") or []) if isinstance(n, dict)]
        filtered_notes = notes_raw if include_system else [n for n in notes_raw if not bool(n.get("system", False))]
        if not filtered_notes:
            if (discussion_id or note_id is not None) and not notes_raw:
                completeness["comprehensive"] = False
                completeness.setdefault("reasons", []).append("missing_latest_note_identity")
            continue
        is_unresolved = _is_discussion_unresolved(filtered_notes)
        if is_unresolved:
            unresolved_count += 1
        elif _is_discussion_resolved(filtered_notes):
            resolved_ids.add(str(disc.get("id") or ""))
        if unresolved_only and not is_unresolved:
            continue
        notes = [_note_summary(n) for n in filtered_notes]
        item = {"id": str(disc.get("id") or ""), "individual_note": bool(disc.get("individual_note", False)), "unresolved": is_unresolved, "note_count": len(notes), "notes": notes}
        if discussion_id or note_id is not None:
            latest = notes[-1]
            latest_id = latest.get("id")
            if not isinstance(latest_id, int) or isinstance(latest_id, bool) or latest_id <= 0:
                completeness["comprehensive"] = False
                completeness.setdefault("reasons", []).append("missing_latest_note_identity")
            item["latest_note"] = latest
            item["note_url"] = f"{canonical}#note_{latest_id}" if isinstance(latest_id, int) and not isinstance(latest_id, bool) and latest_id > 0 else None
        formatted.append(item)

    chunks_info = write_chunks(
        kind="discussions",
        payload=formatted,
        chunk_dir=chunk_dir,
        handle=f"disc-{handle_prefix}" if handle_prefix else None,
        metadata={"mr_url": canonical, "unresolved_only": unresolved_only, "include_system": include_system},
    )

    preview, omitted_notes_count, preview_truncated = _bound_discussion_preview(formatted)
    first_unresolved = next((d["id"] for d in formatted if d["unresolved"] and d["id"]), None)
    first_open = next((d["id"] for d in formatted if d["id"] and d["id"] not in resolved_ids), None)
    first_resolved = next((d["id"] for d in formatted if d["id"] and d["id"] in resolved_ids), None)
    reply_disc_id = first_unresolved or first_open

    next_candidates: list[dict[str, Any]] = []
    if chunks_info["total_chunks"] > 1 or len(formatted) > len(preview) or preview_truncated:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {chunks_info['handle']} --chunk 1", "reason": "Read full paginated discussions chunk by chunk", "args": {"handle": chunks_info["handle"], "chunk": 1}})
    if reply_disc_id:
        next_candidates.append({"kind": "reply", "command": f"t-gitlab reply --url {canonical} --discussion-id {reply_disc_id} --body <reply>", "reason": "Reply to open discussion thread", "args": {"url": canonical, "discussion_id": reply_disc_id}})
    if first_unresolved:
        next_candidates.append({"kind": "resolve", "command": f"t-gitlab resolve --url {canonical} --discussion-id {first_unresolved} --resolved", "reason": "Resolve an unresolved discussion", "args": {"url": canonical, "discussion_id": first_unresolved, "resolved": True}})
    elif not reply_disc_id and first_resolved:
        next_candidates.append({"kind": "resolve", "command": f"t-gitlab resolve --url {canonical} --discussion-id {first_resolved} --unresolve", "reason": "Reopen resolved discussion thread before replying", "args": {"url": canonical, "discussion_id": first_resolved, "resolved": False}})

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
            "preview_count": len(preview),
            "omitted_from_preview": max(0, len(formatted) - len(preview)),
            "omitted_notes_count": omitted_notes_count,
            "preview_truncated": preview_truncated,
            "unresolved_only": unresolved_only,
            "include_system": include_system,
        },
        "discussions": preview,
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
    """Fetch pinned paginated MR diff with version/limit checks and compact ready inline positions."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_before = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr_before, dict) or not mr_before.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} unavailable", exit_code=EXIT_BLOCKED)
    sha = str(mr_before["sha"]).lower()
    diff_refs = dict(mr_before.get("diff_refs") or {})
    norm_before_refs = _norm_diff_refs(diff_refs)

    versions_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/versions")
    diffs_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/diffs?unidiff=true")
    mr_after = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr_after, dict) or not mr_after.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} became unavailable during diff read", exit_code=EXIT_BLOCKED)
    after_sha = str(mr_after["sha"]).lower()
    norm_after_refs = _norm_diff_refs(mr_after.get("diff_refs") or {})

    completeness = dict(diffs_paged["completeness"])
    completeness["reasons"] = [f"diffs:{r}" for r in (completeness.get("reasons") or [])]
    completeness["pinned"] = True
    completeness["revision_changed"] = False
    collapsed_files: list[str] = []

    if not all(norm_before_refs.values()) or norm_before_refs["head_sha"] != sha:
        completeness["comprehensive"] = False
        completeness["pinned"] = False
        completeness["reasons"].append("mr_diff_refs_incomplete_or_unpinned")

    if after_sha != sha or norm_after_refs != norm_before_refs:
        completeness["comprehensive"] = False
        completeness["pinned"] = False
        completeness["revision_changed"] = True
        completeness["expected_sha"] = sha
        completeness["observed_sha"] = after_sha
        completeness["reasons"].append(f"mr_revision_changed_during_diff:{sha}->{after_sha}")

    if not versions_paged["completeness"]["comprehensive"]:
        _merge_sub_completeness(completeness, versions_paged["completeness"], "versions")
        completeness["versions_unavailable"] = True

    if not versions_paged["items"]:
        completeness["comprehensive"] = False
        completeness["versions_unavailable"] = True
        completeness["reasons"].append("gitlab_diff_versions_unavailable")
    else:
        latest_ver = max(
            versions_paged["items"],
            key=lambda v: int(v["id"]) if type(v.get("id")) is int else 0,
        )
        ver_state = str(latest_ver.get("state") or "").strip().lower()
        if (
            latest_ver.get("overflow")
            or latest_ver.get("without_files")
            or latest_ver.get("timeout")
            or ver_state in _VERSION_LIMIT_STATES
        ):
            completeness["comprehensive"] = False
            completeness["server_limits_hit"] = True
            completeness["reasons"].append(
                f"gitlab_diff_version_limit:{ver_state or 'overflow_or_timeout'}"
            )
        ver_head = str(latest_ver.get("head_commit_sha") or "").lower()
        ver_base = str(latest_ver.get("base_commit_sha") or "").lower()
        ver_start = str(latest_ver.get("start_commit_sha") or "").lower()
        if (
            (ver_head and ver_head != sha)
            or (ver_base and norm_before_refs["base_sha"] and ver_base != norm_before_refs["base_sha"])
            or (ver_start and norm_before_refs["start_sha"] and ver_start != norm_before_refs["start_sha"])
        ):
            completeness["comprehensive"] = False
            completeness["pinned"] = False
            completeness["reasons"].append("gitlab_diff_version_sha_mismatch")

    raw_items = [
        {**item, "diff": redact_secrets(str(item.get("diff") or ""))}
        if isinstance(item, dict) and isinstance(item.get("diff"), str)
        else item
        for item in diffs_paged["items"]
    ]
    for item in raw_items:
        if isinstance(item, dict) and (bool(item.get("collapsed")) or bool(item.get("too_large"))):
            collapsed_files.append(str(item.get("new_path") or item.get("old_path") or "unknown"))
    if collapsed_files:
        completeness["comprehensive"] = False
        completeness["server_limits_hit"] = True
        completeness["reasons"].append("gitlab_diff_collapsed_or_too_large_files")
    completeness["collapsed_files"] = collapsed_files[:DIFF_COLLAPSED_PREVIEW_LIMIT]
    completeness["collapsed_files_count"] = len(collapsed_files)
    completeness["collapsed_files_truncated"] = len(collapsed_files) > DIFF_COLLAPSED_PREVIEW_LIMIT

    can_emit_positions = bool(completeness["comprehensive"] and completeness["pinned"])
    items: list[dict[str, Any]] = []
    total_positions = 0
    first_position: dict[str, Any] | None = None
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        positions = build_inline_positions(item, diff_refs=norm_before_refs, mr_url=canonical) if can_emit_positions else []
        if positions and first_position is None:
            first_position = positions[0]
        total_positions += len(positions)
        enriched = {**item}
        if positions:
            enriched["inline_positions"] = positions
        items.append(enriched)

    summaries = [summarize_diff_item(d) for d in items]
    chunks_info = write_chunks(
        kind="diff",
        payload=items,
        chunk_dir=chunk_dir,
        handle=f"diff-{handle_prefix}" if handle_prefix else None,
        metadata={"mr_url": canonical, "sha": sha, "diff_refs": diff_refs, "pinned": completeness["pinned"]},
    )

    next_candidates: list[dict[str, Any]] = []
    if completeness["revision_changed"] or "gitlab_diff_version_sha_mismatch" in completeness["reasons"]:
        next_candidates.append({"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "MR revision changed during diff collection; fetch fresh diff", "args": {"url": canonical}})
    elif chunks_info["total_chunks"] > 0:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {chunks_info['handle']} --chunk 1", "reason": "Read full unidiff hunks and ready inline_positions chunk by chunk", "args": {"handle": chunks_info["handle"], "chunk": 1}})
    if can_emit_positions:
        if first_position is not None:
            pos_arg = json.dumps(first_position, ensure_ascii=True, separators=(",", ":"))
            pos_b64 = base64.urlsafe_b64encode(pos_arg.encode("utf-8")).decode("ascii")
            next_candidates.append(
                {
                    "kind": "comment_line",
                    "command": f"t-gitlab comment-line --url {canonical} --position-b64 {pos_b64} --body <comment>",
                    "reason": "Publish inline comment using ready position",
                    "args": {"url": canonical, "position_b64": pos_b64, "position": first_position},
                }
            )
        next_candidates.append({"kind": "approve", "command": f"t-gitlab approve --url {canonical} --expected-sha {sha}", "reason": "Approve MR at this reviewed head SHA", "args": {"url": canonical, "expected_sha": sha}})

    exit_code = EXIT_OK if completeness["comprehensive"] else EXIT_INCOMPLETE
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": completeness["comprehensive"],
        "command": "diff",
        "mr_url": canonical,
        "sha": sha,
        "diff_refs": diff_refs,
        "summary": {
            "total_files": len(summaries),
            "total_added_lines": sum(s["added_lines"] for s in summaries),
            "total_removed_lines": sum(s["removed_lines"] for s in summaries),
            "collapsed_count": len(collapsed_files),
            "inline_positions_count": total_positions,
        },
        "files": summaries[:DIFF_PREVIEW_LIMIT],
        "first_inline_position": first_position,
        "completeness": completeness,
        "chunks": chunks_info,
        "next_actions": build_next_actions(next_candidates),
    }
    if not completeness["comprehensive"]:
        payload["error"] = {"code": "incomplete_diff", "message": "MR diff is incomplete, unpinned, or hit GitLab server diff limits", "hint": "Inspect completeness.collapsed_files and completeness.reasons", "details": completeness}
    return payload, exit_code


def read_chunk_cmd(*, handle: str, chunk: int, chunk_dir: str | Path | None = None) -> tuple[dict[str, Any], int]:
    result = _read_chunk(handle, chunk, chunk_dir=chunk_dir)
    next_candidates: list[dict[str, Any]] = []
    if result["has_more"] and result["next_chunk"] is not None:
        next_candidates.append({"kind": "read_chunk", "command": f"t-gitlab read-chunk --handle {result['handle']} --chunk {result['next_chunk']}", "reason": "Read next chunk", "args": {"handle": result["handle"], "chunk": result["next_chunk"]}})
    if not result.get("kind"):
        raise TGitlabError("chunk_malformed", "Chunk file is missing payload kind", exit_code=EXIT_INVALID)
    return {"schema": SCHEMA_VERSION, "ok": True, "command": "read-chunk", **result, "next_actions": build_next_actions(next_candidates)}, EXIT_OK
