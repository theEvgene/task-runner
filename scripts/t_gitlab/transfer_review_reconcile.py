"""Readback reconciliation for interrupted transfer-review mutations."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from . import SCHEMA_VERSION
from .models import EXIT_OK, TGitlabError, parse_mr_url, valid_note_id
from .reconcile_result import _unknown_reconcile
from .transfer_review import _current_actor, _final_readback_notes, _matching_notes, _mismatch_reason
from .transfer_review_evidence import verify_transfer_input
from .transfer_review_input import load_review_input
from .transfer_review_matching import _known_discussion_id
from .transfer_review_rules import classify_response, desired_body_for, validate_transfer_content


def _verified(op_id: str | None, cmd: str, mr_url: str, **fields: Any) -> dict[str, Any]:
    actions = fields.pop("next_actions", [])
    return {"schema": SCHEMA_VERSION, "ok": True, "verified": True, "reconciled": True,
            "op_id": op_id, "command": cmd, "mr_url": mr_url, **fields, "next_actions": actions}


def reconcile_transfer_review(
    client: Any, op_record: dict[str, Any], pre_write: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    cmd = "transfer-review"
    op_id = op_record.get("op_id")
    req = op_record.get("params") if isinstance(op_record.get("params"), dict) else (
        op_record.get("request") if isinstance(op_record.get("request"), dict) else {}
    )
    dest = pre_write.get("destination")
    if isinstance(dest, dict):
        dest = dest.get("mr_url")
    canonical = str(dest or op_record.get("mr_url") or req.get("url") or "")
    fail = lambda c, m, **kw: _unknown_reconcile(op_id, cmd, canonical, c, m, **kw)
    frozen = pre_write.get("approved_rows")
    if frozen is not None:
        if not isinstance(frozen, list) or not frozen or not isinstance(dest, str) or not dest.strip():
            return fail("transfer_review_reconcile_frozen_invalid", "Frozen rows or destination missing, empty, or invalid")
        rows, seen = [], set()
        for item in frozen:
            cid = str(item.get("comment", item.get("id")) or "") if isinstance(item, dict) else ""
            body, path, line = (item.get(k) for k in ("body", "path", "new_line")) if isinstance(item, dict) else (None, None, None)
            if (not cid or cid in seen or not isinstance(body, str) or not body.strip()
                    or not isinstance(path, str) or not path.strip() or type(line) is not int or line < 1):
                return fail("transfer_review_reconcile_frozen_invalid", "Frozen rows malformed, empty, or duplicate IDs")
            seen.add(cid); rows.append({"id": cid, "comment": cid, "body": body, "path": path, "new_line": line})
        raw_sha = pre_write.get("expected_sha")
        sha = str(raw_sha).strip().lower() if isinstance(raw_sha, str) else ""
        if not sha:
            return fail("transfer_review_reconcile_sha_missing", "Expected revision missing for readback")
    else:
        if not req.get("input_file"):
            return fail("transfer_review_reconcile_missing_input", "Operation lacks frozen rows and input_file")
        expected_digest = req.get("input_sha256")
        if not isinstance(expected_digest, str) or not expected_digest.strip():
            return fail("transfer_review_reconcile_missing_input", "Operation lacks frozen rows and a bound input digest")
        try:
            verify_transfer_input({**req, "input_sha256": expected_digest})
            snap = load_review_input({**req, **({"url": canonical} if canonical else {})})
            verify_transfer_input({**req, "input_sha256": expected_digest})
        except TGitlabError as exc:
            return fail("transfer_review_reconcile_input_invalid", f"Saved transfer-review input failed verification: {exc.message}", details={"cause": exc.code})
        canonical = canonical or str(snap.get("mr_url") or "")
        raw_sha = snap.get("expected_sha")
        sha = str(raw_sha).strip().lower() if isinstance(raw_sha, str) else ""
        rows = []
        for comment in snap["comments"]:
            action = classify_response(comment.get("response"))
            if action not in ("transfer_verbatim", "rewrite_and_transfer"):
                continue
            body = desired_body_for(comment, action)
            if any(issue.get("reason") == "rewrite_missing_edited_body"
                   for issue in validate_transfer_content(comment, body, action=action)):
                return fail("transfer_review_reconcile_input_invalid",
                            f"Saved review input contains rewrite without edited_body for comment {comment['id']}",
                            details={"comment": comment["id"], "reason": "rewrite_missing_edited_body"})
            rows.append({"id": comment["id"], "comment": comment["id"], "body": body,
                         "path": comment["path"], "new_line": comment["new_line"]})
        if not rows:
            return fail("transfer_review_reconcile_missing_input", "Saved review input contains no approved rows to verify")
    frozen_actor = pre_write.get("actor")
    frozen_actor_id = pre_write.get("actor_id")
    if (not isinstance(frozen_actor, str) or not frozen_actor.strip()
            or type(frozen_actor_id) is not int or frozen_actor_id < 1):
        return fail("transfer_review_reconcile_missing_input", "Frozen pre-write actor identity is missing or invalid")
    sha = sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""
    if not sha:
        return fail("transfer_review_reconcile_sha_missing", "Expected revision missing or invalid for readback")
    try:
        ident = parse_mr_url(canonical)
    except TGitlabError as exc:
        return fail("transfer_review_reconcile_frozen_invalid", f"Frozen destination is invalid: {exc.message}", details={"cause": exc.code})
    canonical = ident["url"]
    if req.get("url"):
        try:
            requested_url = parse_mr_url(str(req["url"]))["url"]
        except TGitlabError as exc:
            return fail("transfer_review_reconcile_destination_mismatch", f"Requested MR URL is invalid: {exc.message}", details={"cause": exc.code})
        if requested_url != canonical:
            return fail("transfer_review_reconcile_destination_mismatch", "Frozen destination differs from requested MR URL")
    try:
        actor, actor_id = _current_actor(client, ident["host"])
    except TGitlabError as exc:
        return fail("transfer_review_reconcile_actor_mismatch", f"Active GitLab user could not be verified: {exc.message}", details={"cause": exc.code})
    if str(frozen_actor) != actor or frozen_actor_id != actor_id:
        return fail("transfer_review_reconcile_actor_mismatch", "Active GitLab user differs from pre-write actor")
    identity = {"actor": str(frozen_actor), "actor_id": frozen_actor_id, "expected_sha": sha}
    try:
        notes = _final_readback_notes(client, ident, sha)
    except TGitlabError as exc:
        return fail("transfer_review_reconcile_incomplete", f"Discussion readback failed: {exc.message}", details={"cause": exc.code})
    result = op_record.get("result")
    saved = result.get("rows", []) if isinstance(result, dict) else []
    if not isinstance(saved, list) or not all(isinstance(item, dict) for item in saved):
        return fail("transfer_review_reconcile_incomplete", "Invalid saved review rows")
    known = {}
    for item in saved:
        nid, did = item.get("note_id"), item.get("discussion_id")
        if nid is None and did is None:
            continue  # Lost POST response: only the frozen content and actor are available.
        cid = item.get("comment")
        if (not isinstance(cid, str) or cid in known
                or (nid is not None and not valid_note_id(nid))
                or (did is not None and not _known_discussion_id(did))):
            return fail("transfer_review_reconcile_incomplete", "Invalid saved note identity")
        known[cid] = (nid, did)
    matches_by_row = []
    for row in rows:
        matches = _matching_notes(notes, row, **identity)
        if row["id"] in known:
            nid, did = known[row["id"]]
            matches = [note for note in matches
                       if (nid is None or note["id"] == nid)
                       and (did is None or note["discussion_id"] == did)]
        matches_by_row.append((row, matches))
    note_claims = Counter((note.get("id"), note.get("discussion_id"))
                          for _, matches in matches_by_row for note in matches)
    missing, ambiguous, author_bad, rev_bad = [], [], [], []
    for row, matches in matches_by_row:
        if len(matches) == 1 and note_claims[(matches[0].get("id"), matches[0].get("discussion_id"))] == 1:
            continue
        missing.append(row["id"])
        if matches:
            ambiguous.append(row["id"])
            continue
        reason = _mismatch_reason(notes, row, **identity)
        (author_bad if reason == "author" else rev_bad if reason == "revision" else []).append(row["id"])
    if not missing:
        return _verified(op_id, "transfer-review", canonical, confirmed=len(rows), pending_retry=0), EXIT_OK
    details = {"missing_comment_ids": missing, "confirmed": len(rows) - len(missing), "author_mismatch_comment_ids": author_bad,
               "revision_mismatch_comment_ids": rev_bad, "ambiguous_comment_ids": ambiguous}
    if author_bad:
        return fail("transfer_review_reconcile_author_mismatch", "Final readback author identity differs from frozen actor", details=details)
    if rev_bad:
        return fail("transfer_review_reconcile_revision_mismatch", "Final readback revision differs from frozen expected SHA", details=details)
    return fail("transfer_review_reconcile_incomplete", f"{len(missing)} approved comment(s) not confirmed; rerun transfer-review --apply", details=details)
