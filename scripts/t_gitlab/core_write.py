"""Review write operations: reply, resolve, comment-line, and approve with readback verification."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .diff_parser import (
    _norm_path,
    parse_inline_position_input,
    resolve_new_side_position,
    validate_ready_position,
)
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    redact_secrets,
    valid_note_id,
    validate_sha,
)


def _is_resolved_thread(discussion: dict[str, Any]) -> bool:
    notes = [n for n in (discussion.get("notes") or []) if isinstance(n, dict)]
    resolvable = [n for n in notes if bool(n.get("resolvable"))]
    return bool(resolvable) and all(n.get("resolved") is True for n in resolvable)


def prewrite_snapshot_reply(client: GitLabClient, *, mr_url: str, discussion_id: str) -> dict[str, Any]:
    ident = parse_mr_url(mr_url)
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    try:
        user = client.get(host, "/user")
        actor = str(user.get("username") or "") if isinstance(user, dict) else ""
        disc = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{discussion_id}")
    except TGitlabError:
        return {"baseline_complete": False}
    if not actor or not isinstance(disc, dict) or not disc.get("id"):
        return {"baseline_complete": False}
    raw_notes = disc.get("notes")
    if not isinstance(raw_notes, list) or not all(isinstance(n, dict) and valid_note_id(n.get("id")) for n in raw_notes):
        return {"baseline_complete": False}
    notes = [n["id"] for n in raw_notes]
    return {"baseline_complete": True, "actor": actor, "existing_note_ids": notes}


def prewrite_snapshot_comment_line(client: GitLabClient, *, mr_url: str) -> dict[str, Any]:
    ident = parse_mr_url(mr_url)
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    try:
        user = client.get(host, "/user")
        actor = str(user.get("username") or "") if isinstance(user, dict) else ""
        mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
    except TGitlabError:
        return {"baseline_complete": False}
    if not actor or not isinstance(mr, dict) or not mr.get("sha") or not paged["completeness"]["comprehensive"]:
        return {"baseline_complete": False}
    refs = mr.get("diff_refs") if isinstance(mr.get("diff_refs"), dict) else {}
    note_ids = [
        n.get("id")
        for d in paged["items"]
        if isinstance(d, dict)
        for n in (d.get("notes") or [])
        if isinstance(n, dict) and n.get("id") is not None
    ]
    return {
        "baseline_complete": True,
        "actor": actor,
        "head_sha": str(mr["sha"]).lower(),
        "diff_refs": {k: str(refs.get(k) or "").lower() for k in ("base_sha", "start_sha", "head_sha")},
        "existing_note_ids": note_ids,
    }


def reply_discussion(
    client: GitLabClient,
    *,
    mr_url: str,
    discussion_id: str,
    body: str,
    allow_resolved: bool = False,
    plan_only: bool = False,
) -> tuple[dict[str, Any], int]:
    """Reply to any author's open discussion thread and verify presence via readback."""
    ident = parse_mr_url(mr_url)
    clean_disc = (discussion_id or "").strip()
    if not clean_disc or "/" in clean_disc or "?" in clean_disc:
        raise TGitlabError("invalid_discussion_id", f"Invalid --discussion-id: {discussion_id!r}", exit_code=EXIT_INVALID)
    clean_body = (body or "").strip()
    if not clean_body:
        raise TGitlabError("empty_body", "Reply body must be non-empty", exit_code=EXIT_INVALID)

    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    disc_path = f"/projects/{proj}/merge_requests/{iid}/discussions/{clean_disc}"
    notes_path = f"{disc_path}/notes"

    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "reply",
            "mr_url": canonical,
            "discussion_id": clean_disc,
            "endpoint": f"POST {notes_path}",
            "body_preview": redact_secrets(clean_body[:160]),
            "next_actions": [],
        }, EXIT_OK

    user = client.get(host, "/user")
    if not isinstance(user, dict) or not user.get("username"):
        raise TGitlabError("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab account", exit_code=EXIT_BLOCKED)
    actor = str(user["username"])

    disc = client.get(host, disc_path)
    if not isinstance(disc, dict) or str(disc.get("id") or "") != clean_disc:
        raise TGitlabError("discussion_not_found", f"Discussion {clean_disc} not found on MR !{iid}", exit_code=EXIT_BLOCKED, next_actions=[{"kind": "discussions", "command": f"t-gitlab discussions --url {canonical}", "reason": "List MR discussions", "args": {"url": canonical}}])
    if _is_resolved_thread(disc) and not allow_resolved:
        raise TGitlabError("discussion_resolved", f"Discussion {clean_disc} is already resolved", exit_code=EXIT_BLOCKED, hint="Reopen first or pass --allow-resolved", next_actions=[{"kind": "resolve", "command": f"t-gitlab resolve --url {canonical} --discussion-id {clean_disc} --unresolve", "reason": "Reopen discussion", "args": {"url": canonical, "discussion_id": clean_disc, "resolved": False}}])

    created = client.post(host, notes_path, {"body": clean_body})
    created_id = created.get("id") if isinstance(created, dict) else None
    if not valid_note_id(created_id):
        raise TGitlabError("reply_unconfirmed", "GitLab POST reply returned no valid note ID", exit_code=EXIT_UNKNOWN_MUTATION)

    verified_disc = client.get(host, disc_path)
    verified_notes = [n for n in ((verified_disc or {}).get("notes") or []) if isinstance(n, dict)]
    matched = next((n for n in verified_notes if valid_note_id(n.get("id")) and n["id"] == created_id), None)
    if matched is None:
        raise TGitlabError("readback_verification_failed", f"Created reply note {created_id} missing on readback", exit_code=EXIT_UNKNOWN_MUTATION)
    matched_author = (matched.get("author") or {}).get("username") if isinstance(matched.get("author"), dict) else None
    if not matched_author or matched_author != actor:
        raise TGitlabError("readback_actor_mismatch", f"Note {created_id} author {matched_author!r} != {actor!r}", exit_code=EXIT_UNKNOWN_MUTATION)
    if str(matched.get("body") or "").strip() != clean_body:
        raise TGitlabError("readback_body_mismatch", f"Readback body mismatch for note {created_id}", exit_code=EXIT_UNKNOWN_MUTATION)

    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "reply",
        "mr_url": canonical,
        "discussion_id": clean_disc,
        "note_id": created_id,
        "note_url": f"{canonical}#note_{created_id}",
        "author": actor,
        "next_actions": build_next_actions([
            {"kind": "resolve", "command": f"t-gitlab resolve --url {canonical} --discussion-id {clean_disc} --resolved", "reason": "Mark discussion resolved", "args": {"url": canonical, "discussion_id": clean_disc, "resolved": True}},
            {"kind": "discussions", "command": f"t-gitlab discussions --url {canonical} --unresolved", "reason": "Review remaining unresolved discussions", "args": {"url": canonical, "unresolved": True}},
        ]),
    }, EXIT_OK


def resolve_discussion(client: GitLabClient, *, mr_url: str, discussion_id: str, resolved: bool, plan_only: bool = False) -> tuple[dict[str, Any], int]:
    """Resolve or unresolve a discussion thread and confirm via readback."""
    ident = parse_mr_url(mr_url)
    clean_disc = (discussion_id or "").strip()
    if not clean_disc or "/" in clean_disc or "?" in clean_disc:
        raise TGitlabError("invalid_discussion_id", f"Invalid --discussion-id: {discussion_id!r}", exit_code=EXIT_INVALID)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    disc_path = f"/projects/{proj}/merge_requests/{iid}/discussions/{clean_disc}"

    if plan_only:
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "resolve", "mr_url": canonical, "discussion_id": clean_disc, "resolved": bool(resolved), "endpoint": f"PUT {disc_path}", "next_actions": []}, EXIT_OK

    client.put(host, disc_path, {"resolved": bool(resolved)})
    disc = client.get(host, disc_path)
    notes = [n for n in ((disc or {}).get("notes") or []) if isinstance(n, dict) and bool(n.get("resolvable"))]
    if not notes:
        raise TGitlabError("discussion_not_resolvable", f"Discussion {clean_disc} has no resolvable notes", exit_code=EXIT_BLOCKED)
    want = bool(resolved)
    if not all(n.get("resolved") is want for n in notes):
        raise TGitlabError(
            "resolve_readback_mismatch",
            f"Discussion {clean_disc} notes did not all reach resolved={want}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"expected_resolved": want, "note_states": [n.get("resolved") for n in notes]},
        )
    actual_resolved = want
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "resolve",
        "mr_url": canonical,
        "discussion_id": clean_disc,
        "resolved": actual_resolved,
        "next_actions": build_next_actions([{"kind": "discussions", "command": f"t-gitlab discussions --url {canonical} --unresolved", "reason": "Inspect remaining unresolved discussions", "args": {"url": canonical, "unresolved": True}}]),
    }, EXIT_OK


def _verify_inline_readback_position(rb_pos: dict[str, Any], sent_pos: dict[str, Any], clean_sha: str) -> None:
    if _norm_path(str(rb_pos.get("new_path") or "")) != _norm_path(str(sent_pos["new_path"])) or rb_pos.get("new_line") != sent_pos["new_line"]:
        raise TGitlabError("readback_position_mismatch", f"Inline readback position {rb_pos} mismatch", exit_code=EXIT_UNKNOWN_MUTATION)
    rb_sha = str(rb_pos.get("head_sha") or "").lower()
    if rb_sha != clean_sha:
        raise TGitlabError(
            "readback_sha_mismatch",
            f"Inline readback head_sha {rb_sha!r} != expected {clean_sha!r}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"expected_sha": clean_sha, "observed_head_sha": rb_sha},
        )
    if _norm_path(str(rb_pos.get("old_path") or "")) != _norm_path(str(sent_pos["old_path"])):
        raise TGitlabError("readback_position_mismatch", f"Inline readback old_path {rb_pos.get('old_path')!r} mismatch", exit_code=EXIT_UNKNOWN_MUTATION)
    for ref_key in ("base_sha", "start_sha"):
        if str(rb_pos.get(ref_key) or "").lower() != str(sent_pos[ref_key]).lower():
            raise TGitlabError("readback_position_mismatch", f"Inline readback {ref_key} mismatch", exit_code=EXIT_UNKNOWN_MUTATION)
    if sent_pos.get("old_line") is not None and "old_line" not in rb_pos:
        raise TGitlabError("readback_position_mismatch", "Inline readback missing old_line", exit_code=EXIT_UNKNOWN_MUTATION)
    if "old_line" in rb_pos:
        expected_old = sent_pos.get("old_line")
        if expected_old is None and rb_pos["old_line"] is not None:
            raise TGitlabError("readback_position_mismatch", f"Inline readback unexpected old_line={rb_pos['old_line']!r} on added line", exit_code=EXIT_UNKNOWN_MUTATION)
        if expected_old is not None and rb_pos["old_line"] != expected_old:
            raise TGitlabError("readback_position_mismatch", f"Inline readback old_line {rb_pos['old_line']!r} != {expected_old!r}", exit_code=EXIT_UNKNOWN_MUTATION)


def comment_line(
    client: GitLabClient,
    *,
    mr_url: str,
    path: str | None = None,
    new_line: int | None = None,
    expected_sha: str | None = None,
    position: dict[str, Any] | str | None = None,
    body: str,
    plan_only: bool = False,
    on_before_post: Any | None = None,
) -> tuple[dict[str, Any], int]:
    """Publish an inline review comment ONLY on an existing added/context new-side line."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    clean_body = (body or "").strip()
    if not clean_body:
        raise TGitlabError("empty_body", "Inline comment body must be non-empty", exit_code=EXIT_INVALID)

    parsed_pos: dict[str, Any] | None = None
    if position is not None:
        if any(v is not None and v != "" for v in (path, new_line, expected_sha)):
            raise TGitlabError(
                "conflicting_position_options",
                "Pass either position or path/new_line/expected_sha, not both",
                exit_code=EXIT_INVALID,
            )
        parsed_pos = parse_inline_position_input(position, mr_url=canonical)
        clean_sha = parsed_pos["head_sha"]
    else:
        if not (path or "").strip() or new_line is None or expected_sha is None:
            raise TGitlabError("missing_position", "Provide either ready position or path, new_line, and expected_sha", exit_code=EXIT_INVALID)
        clean_sha = validate_sha(expected_sha)

    if plan_only:
        return {
            "schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "comment-line",
            "mr_url": canonical, "expected_sha": clean_sha, "endpoint": f"POST /projects/{proj}/merge_requests/{iid}/discussions",
            "next_actions": [], **({"position": parsed_pos} if parsed_pos is not None else {"path": str(path).strip(), "new_line": int(new_line)}),  # type: ignore[arg-type]
        }, EXIT_OK

    diff_action = [{"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Read updated diff and ready positions", "args": {"url": canonical}}]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    observed_sha = str((mr or {}).get("sha") or "").lower()
    if not observed_sha:
        raise TGitlabError("mr_unavailable", f"MR !{iid} head SHA unavailable", exit_code=EXIT_BLOCKED)
    if observed_sha != clean_sha:
        raise TGitlabError("sha_mismatch", f"MR revision changed: expected {clean_sha}, observed {observed_sha}", exit_code=EXIT_BLOCKED, details={"expected_sha": clean_sha, "observed_sha": observed_sha}, next_actions=diff_action)
    diff_refs = (mr or {}).get("diff_refs") or {}
    if parsed_pos is not None:
        for rk in ("base_sha", "start_sha", "head_sha"):
            obs_ref = str(diff_refs.get(rk) or "").lower()
            if obs_ref and obs_ref != parsed_pos[rk]:
                raise TGitlabError("sha_mismatch", f"MR diff_refs.{rk} changed: expected {parsed_pos[rk]}, observed {obs_ref}", exit_code=EXIT_BLOCKED, details={"ref": rk, "expected_sha": clean_sha, "observed_sha": observed_sha, "expected_diff_refs": {k: parsed_pos[k] for k in ("base_sha", "start_sha", "head_sha")}, "observed_diff_refs": diff_refs}, next_actions=diff_action)

    diffs_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/diffs?unidiff=true")
    if not diffs_paged["completeness"]["comprehensive"]:
        raise TGitlabError("incomplete_diff", "Cannot validate diff line: incomplete pagination", exit_code=EXIT_INCOMPLETE, details=diffs_paged["completeness"])

    mr_after = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    after_sha = str((mr_after or {}).get("sha") or "").lower()
    after_refs = (mr_after or {}).get("diff_refs") or {}
    if after_sha != observed_sha or after_refs != diff_refs:
        raise TGitlabError("sha_mismatch", f"MR revision moved while loading diff: expected {clean_sha}, observed {after_sha or observed_sha}", exit_code=EXIT_BLOCKED, details={"expected_sha": clean_sha, "observed_sha": after_sha or observed_sha, "expected_diff_refs": diff_refs, "observed_diff_refs": after_refs}, next_actions=diff_action)

    if parsed_pos is not None:
        gitlab_pos = validate_ready_position(diffs=diffs_paged["items"], diff_refs=diff_refs, ready_position=parsed_pos, mr_url=canonical)
    else:
        gitlab_pos = resolve_new_side_position(diffs=diffs_paged["items"], diff_refs=diff_refs, target_path=str(path), new_line=int(new_line), mr_url=canonical)  # type: ignore[arg-type]

    user = client.get(host, "/user")
    if not isinstance(user, dict) or not user.get("username"):
        raise TGitlabError("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab account", exit_code=EXIT_BLOCKED)
    actor = str(user["username"])
    if on_before_post is not None:
        on_before_post({"position": gitlab_pos})
    created = client.post(host, f"/projects/{proj}/merge_requests/{iid}/discussions", {"body": clean_body, "position": gitlab_pos})
    disc_id = str((created or {}).get("id") or "")
    notes = [n for n in ((created or {}).get("notes") or []) if isinstance(n, dict)]
    note_id = notes[0].get("id") if notes else None
    if not disc_id or note_id is None:
        raise TGitlabError("comment_line_unconfirmed", "POST inline discussion returned no ID", exit_code=EXIT_UNKNOWN_MUTATION)

    readback = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{disc_id}")
    matched = next((n for n in ((readback or {}).get("notes") or []) if isinstance(n, dict) and n.get("id") == note_id), None)
    if matched is None:
        raise TGitlabError("readback_verification_failed", f"Inline discussion {disc_id} missing on readback", exit_code=EXIT_UNKNOWN_MUTATION)
    matched_author = (matched.get("author") or {}).get("username") if isinstance(matched.get("author"), dict) else None
    if not matched_author or matched_author != actor:
        raise TGitlabError("readback_actor_mismatch", f"Inline note {note_id} author {matched_author!r} != {actor!r}", exit_code=EXIT_UNKNOWN_MUTATION)
    if str(matched.get("body") or "").strip() != clean_body:
        raise TGitlabError("readback_body_mismatch", f"Readback body mismatch for inline note {note_id}", exit_code=EXIT_UNKNOWN_MUTATION)
    rb_pos = matched.get("position") if isinstance(matched.get("position"), dict) else {}
    _verify_inline_readback_position(rb_pos, gitlab_pos, clean_sha)

    return {"schema": SCHEMA_VERSION, "ok": True, "verified": True, "command": "comment-line", "mr_url": canonical, "discussion_id": disc_id, "note_id": note_id, "author": actor, "position": gitlab_pos, "next_actions": build_next_actions([{"kind": "discussions", "command": f"t-gitlab discussions --url {canonical} --unresolved", "reason": "Inspect unresolved discussions", "args": {"url": canonical, "unresolved": True}}])}, EXIT_OK


def approve_mr(client: GitLabClient, *, mr_url: str, expected_sha: str, plan_only: bool = False) -> tuple[dict[str, Any], int]:
    """Approve MR verifying active account AND reviewed --expected-sha; return both SHAs on drift."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    clean_sha = validate_sha(expected_sha)

    if plan_only:
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "approve", "mr_url": canonical, "expected_sha": clean_sha, "endpoint": f"POST /projects/{proj}/merge_requests/{iid}/approve", "next_actions": []}, EXIT_OK

    user = client.get(host, "/user")
    if not isinstance(user, dict) or not user.get("username") or user.get("id") is None:
        raise TGitlabError("gitlab_user_unconfirmed", "Could not confirm active Lenovo GitLab user", exit_code=EXIT_BLOCKED)
    actor, actor_id = str(user["username"]), int(user["id"])

    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    observed_sha = str((mr or {}).get("sha") or "").lower()
    if not observed_sha:
        raise TGitlabError("mr_unavailable", f"MR !{iid} head SHA unavailable", exit_code=EXIT_BLOCKED)
    if observed_sha != clean_sha:
        raise TGitlabError(
            "sha_mismatch",
            f"MR revision changed since review: expected {clean_sha}, observed {observed_sha}",
            exit_code=EXIT_BLOCKED,
            hint="Inspect updated diff before approving",
            details={"expected_sha": clean_sha, "observed_sha": observed_sha},
            next_actions=[
                {"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Read new MR changes", "args": {"url": canonical}},
                {"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Check MR overview", "args": {"url": canonical}},
            ],
        )

    client.post(host, f"/projects/{proj}/merge_requests/{iid}/approve", {"sha": clean_sha})
    approvals = client.get(host, f"/projects/{proj}/merge_requests/{iid}/approvals")
    found_actor = any(isinstance(e, dict) and isinstance(e.get("user"), dict) and (e["user"].get("id") == actor_id or e["user"].get("username") == actor) for e in (approvals or {}).get("approved_by") or [])
    if not found_actor:
        raise TGitlabError("approve_readback_missing", f"Approval by {actor!r} missing on approvals readback", exit_code=EXIT_UNKNOWN_MUTATION)
    after_mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    after_sha = str((after_mr or {}).get("sha") or "").lower()
    if after_sha != clean_sha:
        raise TGitlabError("sha_mismatch", f"MR head moved during approval: expected {clean_sha}, observed {after_sha}", exit_code=EXIT_BLOCKED, details={"expected_sha": clean_sha, "observed_sha": after_sha}, next_actions=[{"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Read new MR changes", "args": {"url": canonical}}])
    return {"schema": SCHEMA_VERSION, "ok": True, "verified": True, "command": "approve", "mr_url": canonical, "account": actor, "expected_sha": clean_sha, "observed_sha": after_sha, "next_actions": build_next_actions([{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect post-approval MR state", "args": {"url": canonical}}])}, EXIT_OK
