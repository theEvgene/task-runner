"""Reconciliation logic for interrupted operations using op_id + read-only GitLab readback."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from . import SCHEMA_VERSION
from .ci_retry import reconcile_job_retry
from .core_mr import created_mr_mismatches
from .core_rebase import reconcile_rebase_readback
from .diff_parser import _norm_path
from .gitlab_client import GitLabClient, encode_project
from .core_approval import reconcile_approval
from .reconcile_result import _not_observed, _unknown_reconcile
from .models import (
    EXIT_BLOCKED,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    valid_note_id,
    validate_host,
    validate_project_path,
)

_IMAGE_TRAILING_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<url>/uploads/[^)\s]+)\)\s*$")


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _verified(op_id: str | None, cmd: str, mr_url: str, **fields: Any) -> dict[str, Any]:
    actions = fields.pop("next_actions", [])
    return {"schema": SCHEMA_VERSION, "ok": True, "verified": True, "reconciled": True,
            "op_id": op_id, "command": cmd, "mr_url": mr_url, **fields, "next_actions": actions}


def reconcile_mutation_readback(
    client: GitLabClient,
    op_record: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Read GitLab state to prove whether a previously submitted mutation already landed."""
    cmd = str(op_record.get("command") or "")
    params = op_record.get("params") or {}
    pre_write = op_record.get("pre_write") or {}
    op_id = op_record.get("op_id")

    if cmd == "reply":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        def unconfirmed(code, message):
            return _unknown_reconcile(op_id, cmd, canonical, code, message)

        disc_id = str(params.get("discussion_id") or "")
        body = str(params.get("body") or "").strip()
        user = client.get(host, "/user")
        actor = str((user or {}).get("username") or "") if isinstance(user, dict) else ""
        if not actor:
            return unconfirmed("reply_reconcile_actor_unconfirmed", "Could not confirm active GitLab user")
        if pre_write.get("actor") and str(pre_write["actor"]) != actor:
            return unconfirmed("reply_reconcile_actor_mismatch", "Active GitLab user differs from pre-write actor")
        if not isinstance(pre_write.get("existing_note_ids"), list) or not pre_write["existing_note_ids"] or pre_write.get("baseline_complete") is False:
            return unconfirmed("reply_reconcile_baseline_incomplete", "Pre-write reply note baseline missing or incomplete")
        disc = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{disc_id}")
        if not isinstance(disc, dict) or disc.get("id") != disc_id or not isinstance(disc.get("notes"), list):
            return unconfirmed("reply_reconcile_discussion_unconfirmed", "Readback did not identify the requested discussion and its notes")
        if not all(valid_note_id(value) for value in pre_write["existing_note_ids"]):
            return unconfirmed("reply_reconcile_baseline_incomplete", "Pre-write reply note baseline contains invalid IDs")
        existing_ids = set(pre_write["existing_note_ids"])
        notes = [n for n in ((disc or {}).get("notes") or []) if isinstance(n, dict)]
        candidates = [
            n
            for n in notes
            if isinstance(n.get("author"), dict)
            and n["author"].get("username") == actor
            and str(n.get("body") or "").strip() == body
        ]
        if any(not valid_note_id(n.get("id")) for n in candidates):
            return unconfirmed("reply_reconcile_note_id_unconfirmed", "Matching reply has no valid GitLab note ID")
        candidates = [n for n in candidates if n["id"] not in existing_ids]
        if "acknowledged_note_id" not in pre_write:
            return unconfirmed("reply_ownership_unconfirmed", "No operation-owned reply ID was acknowledged")
        if "acknowledged_note_id" in pre_write:
            acknowledged = pre_write["acknowledged_note_id"]
            candidates = [n for n in candidates if valid_note_id(acknowledged) and n["id"] == acknowledged]
            if not candidates:
                return unconfirmed("reply_acknowledgement_unconfirmed",
                                          "GitLab acknowledged the reply, but readback cannot verify its ID, author and body")
        if len(candidates) > 1:
            return _unknown_reconcile(
                op_id,
                cmd,
                canonical,
                "reply_reconcile_ambiguous",
                f"Multiple ({len(candidates)}) matching reply notes found; cannot uniquely attribute",
                details={"candidate_note_ids": [c.get("id") for c in candidates]},
            )
        if len(candidates) == 1:
            note_id = candidates[0]["id"]
            return _verified(op_id, "reply", canonical, discussion_id=disc_id, note_id=note_id, acknowledged_note_id=acknowledged,
                             note_url=f"{canonical}#note_{note_id}", author=actor, next_actions=build_next_actions([
                                 {"kind": "resolve",
                                  "command": f"t-gitlab resolve --url {canonical} --discussion-id {disc_id} --resolved",
                                  "reason": "Mark discussion resolved if fixed",
                                  "args": {"url": canonical, "discussion_id": disc_id, "resolved": True}}])), EXIT_OK
        return unconfirmed("reply_reconcile_unconfirmed", "Reply identity could not be verified")

    if cmd == "resolve":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        disc_id = str(params.get("discussion_id") or "")
        want = bool(params.get("resolved", True))
        from .remediation_guard import resolution_matches
        if resolution_matches(client, params):
            return _verified(op_id, "resolve", canonical, discussion_id=disc_id, resolved=want), EXIT_OK
        return _not_observed(op_id, cmd, canonical)

    if cmd == "close-mr":
        ident = parse_mr_url(str(params.get("url") or ""))
        mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
        if isinstance(mr, dict) and mr.get("state") == "closed":
            return _verified(op_id, "close-mr", ident["url"]), EXIT_OK
        return _not_observed(op_id, cmd, ident["url"])

    if cmd == "set-draft":
        ident = parse_mr_url(str(params.get("url") or ""))
        want = bool(params.get("draft"))
        mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
        if isinstance(mr, dict) and bool(mr.get("draft")) == want:
            return _verified(op_id, "set-draft", ident["url"], draft=want), EXIT_OK
        return _not_observed(op_id, cmd, ident["url"])

    if cmd == "append-image":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        want_md = str(pre_write.get("uploaded_markdown") or "").strip()
        want_url = str(pre_write.get("upload_url") or "").strip()
        if not want_md and not want_url:
            return _unknown_reconcile(
                op_id,
                cmd,
                canonical,
                "append_image_upload_identity_missing",
                "Uploaded markdown/URL identity was not persisted; cannot verify append-image ownership",
            )
        mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        desc = str((mr or {}).get("description") or "").rstrip()
        pre_desc = pre_write.get("pre_description")
        if pre_desc is not None and desc == str(pre_desc).rstrip():
            return _not_observed(op_id, cmd, canonical)
        m = _IMAGE_TRAILING_RE.search(desc)
        grew = pre_desc is None or len(desc) > len(str(pre_desc).rstrip())
        md_ok = bool(want_md) and desc.endswith(want_md) and grew
        url_ok = (not want_md) and bool(want_url and m and m.group("url") == want_url and grew)
        if md_ok or url_ok:
            return _verified(op_id, "append-image", canonical, markdown=want_md or (m.group(0).strip() if m else ""),
                             upload_url=want_url or (m.group("url") if m else ""), description_length=len(desc)), EXIT_OK
        if pre_desc is not None and desc != str(pre_desc).rstrip():
            return _unknown_reconcile(
                op_id,
                cmd,
                canonical,
                "append_image_unrelated_change",
                "MR description changed without expected uploaded image marker",
            )
        return _not_observed(op_id, cmd, canonical)

    if cmd == "approve":
        return reconcile_approval(client, params=params, pre_write=pre_write, op_id=op_id)

    if cmd == "create-mr":
        host = validate_host(str(params.get("host") or ""))
        proj_enc = encode_project(validate_project_path(str(params.get("project") or "")))
        want_source = str(params.get("source_branch") or "")
        src = quote(want_source, safe="")
        resolved_target = params.get("target_branch")
        if not resolved_target:
            proj_info = client.get(host, f"/projects/{proj_enc}")
            resolved_target = (proj_info or {}).get("default_branch") if isinstance(proj_info, dict) else None
        tgt_q = f"&target_branch={quote(str(resolved_target), safe='')}" if resolved_target else ""
        mrs = client.get(host, f"/projects/{proj_enc}/merge_requests?state=opened&source_branch={src}{tgt_q}&per_page=100")
        if isinstance(mrs, list) and mrs:
            iid = mrs[0].get("iid")
            mr = client.get(host, f"/projects/{proj_enc}/merge_requests/{iid}") if iid is not None else None
            if not isinstance(mr, dict):
                return _not_observed(op_id, cmd, str(params.get("project") or ""))
            mismatches = created_mr_mismatches(mr, params, resolved_target)
            if mismatches:
                raise TGitlabError(
                    "create_mr_readback_mismatch",
                    f"Created MR !{iid} readback does not match the requested target, flags, SHA or description",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    details={"mr_url": mr.get("web_url"), "mismatches": mismatches},
                )
            return _verified(op_id, "create-mr", mr.get("web_url"), iid=iid), EXIT_OK
        return _not_observed(op_id, cmd, str(params.get("project") or ""))

    if cmd == "comment-line":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        body = str(params.get("body") or "").strip()
        pos_param = pre_write.get("position") or params.get("position")
        pos_param = pos_param if isinstance(pos_param, dict) else None
        pre_refs = pre_write.get("diff_refs") if isinstance(pre_write.get("diff_refs"), dict) else {}
        if pos_param is not None:
            want_line = int(pos_param.get("new_line") or 0)
            want_path = _norm_path(str(pos_param.get("new_path") or ""))
            want_old_path = _norm_path(str(pos_param.get("old_path") or ""))
            want_old_line = pos_param.get("old_line")
            expected_sha = str(pos_param.get("head_sha") or "").lower()
            want_base_sha = str(pos_param.get("base_sha") or "").lower()
            want_start_sha = str(pos_param.get("start_sha") or "").lower()
        else:
            want_line = int(params.get("new_line") or 0)
            want_path = _norm_path(str(params.get("path") or ""))
            want_old_path = ""
            want_old_line = None
            expected_sha = str(params.get("expected_sha") or pre_write.get("head_sha") or "").lower()
            want_base_sha = str(pre_refs.get("base_sha") or "").lower()
            want_start_sha = str(pre_refs.get("start_sha") or "").lower()

        user = client.get(host, "/user")
        actor = str(user.get("username") or "") if isinstance(user, dict) else ""
        if not actor:
            return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_actor_unconfirmed", "Could not confirm active GitLab user")
        if pre_write.get("actor") and str(pre_write["actor"]) != actor:
            return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_actor_mismatch", "Active GitLab user differs from pre-write actor")
        if "existing_note_ids" not in pre_write or not isinstance(pre_write.get("existing_note_ids"), list) or pre_write.get("baseline_complete") is False:
            return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_baseline_incomplete", "Pre-write inline discussion baseline missing or incomplete")
        if not expected_sha:
            return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_sha_missing", "Expected head_sha missing for inline reconciliation")
        if pos_param is None:
            return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_position_missing", "Canonical submitted position is unavailable")

        existing_ids = set(pre_write["existing_note_ids"])
        paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
        if not paged["completeness"]["comprehensive"]:
            return _unknown_reconcile(op_id, cmd, canonical, "reconcile_incomplete", "Discussion pagination incomplete during comment-line reconciliation")

        matches: list[tuple[Any, dict[str, Any]]] = []
        for disc in paged["items"]:
            for note in disc.get("notes") or []:
                pos = note.get("position") if isinstance(note, dict) else None
                if not isinstance(pos, dict) or note.get("id") in existing_ids:
                    continue
                note_author = (note.get("author") or {}).get("username") if isinstance(note.get("author"), dict) else None
                if note_author != actor:
                    continue
                if str(pos.get("head_sha") or "").lower() != expected_sha:
                    continue
                if want_base_sha and str(pos.get("base_sha") or "").lower() != want_base_sha:
                    continue
                if want_start_sha and str(pos.get("start_sha") or "").lower() != want_start_sha:
                    continue
                if pos_param is not None:
                    if want_old_line is not None and "old_line" not in pos:
                        continue
                    if _norm_path(str(pos.get("old_path") or "")) != want_old_path or pos.get("old_line") != want_old_line:
                        continue
                if (
                    _norm_path(str(pos.get("new_path") or "")) == want_path
                    and pos.get("new_line") == want_line
                    and str(note.get("body") or "").strip() == body
                ):
                    matches.append((disc.get("id"), note))
        if len(matches) > 1:
            return _unknown_reconcile(
                op_id,
                cmd,
                canonical,
                "comment_line_reconcile_ambiguous",
                f"Multiple ({len(matches)}) matching inline notes found; cannot uniquely attribute",
                details={"candidate_note_ids": [m[1].get("id") for m in matches]},
            )
        if len(matches) == 1:
            disc_id, note = matches[0]
            return _verified(op_id, "comment-line", canonical, discussion_id=disc_id, note_id=note.get("id")), EXIT_OK
        return _unknown_reconcile(op_id, cmd, canonical, "comment_line_reconcile_unproven", "No exact position match is visible; the original POST may still have landed")

    if cmd == "merge-mr":
        from .merge_reconcile import reconcile_merge

        return reconcile_merge(client, op_record)

    if cmd == "job-retry":
        return reconcile_job_retry(client, op_record)

    if cmd == "rebase":
        return reconcile_rebase_readback(client, op_record)

    if cmd == "transfer-review":
        from .transfer_review import _current_actor, _matching_notes, _mismatch_reason, _scan_notes
        from .transfer_review_input import load_review_input
        from .transfer_review_rules import classify_response, desired_body_for
        req = op_record.get("params") if isinstance(op_record.get("params"), dict) else (op_record.get("request") if isinstance(op_record.get("request"), dict) else {})
        dest = pre_write.get("destination")
        if isinstance(dest, dict):
            dest = dest.get("mr_url")
        canonical = str(dest or op_record.get("mr_url") or req.get("url") or "")
        sha = str(pre_write.get("expected_sha") or req.get("expected_sha") or "").lower()
        fail = lambda c, m, **kw: _unknown_reconcile(op_id, cmd, canonical, c, m, **kw)
        frozen = pre_write.get("approved_rows")
        if frozen is not None:
            if not isinstance(frozen, list) or not isinstance(dest, str) or not dest:
                return fail("transfer_review_reconcile_frozen_invalid", "Frozen rows or destination invalid")
            rows, seen = [], set()
            for item in frozen:
                cid = str(item.get("comment", item.get("id")) or "") if isinstance(item, dict) else ""
                body, path, line = (item.get(k) for k in ("body", "path", "new_line")) if isinstance(item, dict) else (None, None, None)
                if not cid or cid in seen or not isinstance(body, str) or not isinstance(path, str) or type(line) is not int or line < 1:
                    return fail("transfer_review_reconcile_frozen_invalid", "Frozen rows malformed or duplicate IDs")
                seen.add(cid); rows.append({"id": cid, "comment": cid, "body": body, "path": path, "new_line": line})
        else:
            if not req.get("input_file"):
                return fail("transfer_review_reconcile_missing_input", "Operation lacks frozen rows and input_file")
            snap = load_review_input({**req, **({"url": canonical} if canonical else {})})
            canonical = canonical or snap["mr_url"]
            sha = sha or str(snap.get("expected_sha") or "").lower()
            rows = [{"id": i["id"], "comment": i["id"], "body": desired_body_for(i, b), "path": i["path"], "new_line": i["new_line"]}
                    for i in snap["comments"] for b in (classify_response(i.get("response")),) if b in ("transfer_verbatim", "rewrite_and_transfer")]
        ident = parse_mr_url(canonical)
        canonical = ident["url"]
        if req.get("url") and parse_mr_url(str(req["url"]))["url"] != canonical:
            return fail("transfer_review_reconcile_destination_mismatch", "Frozen destination differs from requested MR URL")
        if not sha:
            return fail("transfer_review_reconcile_sha_missing", "Expected revision missing for readback")
        actor, actor_id = _current_actor(client, ident["host"])
        if (pre_write.get("actor") and str(pre_write["actor"]) != actor) or (pre_write.get("actor_id") is not None and pre_write.get("actor_id") != actor_id):
            return fail("transfer_review_reconcile_actor_mismatch", "Active GitLab user differs from pre-write actor")
        identity = {"actor": str(pre_write.get("actor") or actor), "actor_id": pre_write.get("actor_id") if pre_write.get("actor_id") is not None else actor_id, "expected_sha": sha}
        notes = _scan_notes(client, ident)
        missing, author_bad, rev_bad = [], [], []
        for row in rows:
            if _matching_notes(notes, row, **identity):
                continue
            missing.append(row["id"])
            reason = _mismatch_reason(notes, row, **identity)
            (author_bad if reason == "author" else rev_bad if reason == "revision" else []).append(row["id"])
        if not missing:
            return _verified(op_id, "transfer-review", canonical, confirmed=len(rows), pending_retry=0), EXIT_OK
        details = {"missing_comment_ids": missing, "confirmed": len(rows) - len(missing), "author_mismatch_comment_ids": author_bad, "revision_mismatch_comment_ids": rev_bad}
        if author_bad:
            return fail("transfer_review_reconcile_author_mismatch", "Final readback author identity differs from frozen actor", details=details)
        if rev_bad:
            return fail("transfer_review_reconcile_revision_mismatch", "Final readback revision differs from frozen expected SHA", details=details)
        return fail("transfer_review_reconcile_incomplete", f"{len(missing)} approved comment(s) not confirmed; rerun transfer-review --apply", details=details)

    raise TGitlabError(
        "reconcile_unsupported",
        f"Readback reconciliation not supported for command {cmd!r}",
        exit_code=EXIT_UNKNOWN_MUTATION,
    )
