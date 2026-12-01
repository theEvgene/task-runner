"""Reconciliation logic for interrupted operations using op_id + read-only GitLab readback."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from . import SCHEMA_VERSION
from .ci_retry import reconcile_job_retry
from .core_mr import _extract_remove_source
from .core_rebase import reconcile_rebase_readback
from .diff_parser import _norm_path
from .gitlab_client import GitLabClient, encode_project
from .models import (
    EXIT_BLOCKED,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    validate_host,
    validate_project_path,
)

_IMAGE_TRAILING_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<url>/uploads/[^)\s]+)\)\s*$")


def _norm(text: str) -> str:
    return " ".join((text or "").split())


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
        disc_id = str(params.get("discussion_id") or "")
        body = str(params.get("body") or "")
        user = client.get(host, "/user")
        actor = str((user or {}).get("username") or "")
        disc = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{disc_id}")
        existing_ids = set(pre_write.get("existing_note_ids") or [])
        notes = [n for n in ((disc or {}).get("notes") or []) if isinstance(n, dict)]
        candidates = [
            n
            for n in notes
            if n.get("id") not in existing_ids
            and (not actor or (n.get("author") or {}).get("username") == actor)
            and _norm(str(n.get("body") or "")) == _norm(body)
        ]
        if candidates:
            winner = candidates[-1]
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "reply",
                "mr_url": canonical,
                "discussion_id": disc_id,
                "note_id": winner.get("id"),
                "author": actor or (winner.get("author") or {}).get("username"),
                "next_actions": build_next_actions(
                    [
                        {
                            "kind": "resolve",
                            "command": f"t-gitlab resolve --url {canonical} --discussion-id {disc_id} --resolved",
                            "reason": "Mark discussion resolved if fixed",
                            "args": {"url": canonical, "discussion_id": disc_id, "resolved": True},
                        }
                    ]
                ),
            }, EXIT_OK
        return _not_observed(op_id, cmd, canonical)

    if cmd == "resolve":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        disc_id = str(params.get("discussion_id") or "")
        want = bool(params.get("resolved", True))
        disc = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{disc_id}")
        notes = [n for n in ((disc or {}).get("notes") or []) if isinstance(n, dict) and bool(n.get("resolvable"))]
        if notes and all(n.get("resolved") is want for n in notes):
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "resolve",
                "mr_url": canonical,
                "discussion_id": disc_id,
                "resolved": want,
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, canonical)

    if cmd == "close-mr":
        ident = parse_mr_url(str(params.get("url") or ""))
        mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
        if isinstance(mr, dict) and mr.get("state") == "closed":
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "close-mr",
                "mr_url": ident["url"],
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, ident["url"])

    if cmd == "set-draft":
        ident = parse_mr_url(str(params.get("url") or ""))
        want = bool(params.get("draft"))
        mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
        if isinstance(mr, dict) and bool(mr.get("draft")) == want:
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "set-draft",
                "mr_url": ident["url"],
                "draft": want,
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, ident["url"])

    if cmd == "append-image":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        desc = str((mr or {}).get("description") or "").rstrip()
        pre_desc = pre_write.get("pre_description")
        if pre_desc is not None and desc == str(pre_desc).rstrip():
            return _not_observed(op_id, cmd, canonical)
        m = _IMAGE_TRAILING_RE.search(desc)
        want_alt = params.get("alt")
        if m and (not want_alt or m.group("alt") == str(want_alt).strip()):
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "append-image",
                "mr_url": canonical,
                "markdown": m.group(0).strip(),
                "upload_url": m.group("url"),
                "description_length": len(desc),
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, canonical)

    if cmd == "approve":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        expected_sha = str(params.get("expected_sha") or "").lower()
        user = client.get(host, "/user")
        actor = str((user or {}).get("username") or "") if isinstance(user, dict) else ""
        actor_id = user.get("id") if isinstance(user, dict) else None
        if not actor and actor_id is None:
            return _not_observed(op_id, cmd, canonical)
        mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        observed_sha = str((mr or {}).get("sha") or "").lower()
        if expected_sha and observed_sha and observed_sha != expected_sha:
            raise TGitlabError(
                "sha_mismatch",
                f"MR revision changed before/during approval reconciliation: expected {expected_sha}, observed {observed_sha}",
                exit_code=EXIT_BLOCKED,
                details={"expected_sha": expected_sha, "observed_sha": observed_sha},
                next_actions=[
                    {"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Read new MR changes", "args": {"url": canonical}},
                    {"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Check MR overview", "args": {"url": canonical}},
                ],
            )
        if expected_sha and not observed_sha:
            return _not_observed(op_id, cmd, canonical)
        approvals = client.get(host, f"/projects/{proj}/merge_requests/{iid}/approvals")
        if any(
            isinstance(e, dict)
            and isinstance(e.get("user"), dict)
            and (
                (bool(actor) and e["user"].get("username") == actor)
                or (actor_id is not None and e["user"].get("id") == actor_id)
            )
            for e in (approvals or {}).get("approved_by") or []
        ):
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "approve",
                "mr_url": canonical,
                "account": actor,
                "expected_sha": expected_sha or None,
                "observed_sha": observed_sha or None,
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, canonical)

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
            mr = client.get(host, f"/projects/{proj_enc}/merge_requests/{iid}") if iid is not None else mrs[0]
            if not isinstance(mr, dict):
                return _not_observed(op_id, cmd, str(params.get("project") or ""))
            mismatches: dict[str, Any] = {}
            if want_source and mr.get("source_branch") != want_source:
                mismatches["source_branch"] = {"expected": want_source, "actual": mr.get("source_branch")}
            if resolved_target and mr.get("target_branch") != resolved_target:
                mismatches["target_branch"] = {"expected": resolved_target, "actual": mr.get("target_branch")}
            if mr.get("squash") is not True:
                mismatches["squash"] = {"expected": True, "actual": mr.get("squash")}
            if _extract_remove_source(mr) is not True:
                mismatches["remove_source_branch"] = {"expected": True, "actual": _extract_remove_source(mr)}
            if params.get("expected_sha") and str(mr.get("sha") or "").lower() != str(params["expected_sha"]).lower():
                mismatches["sha"] = {"expected": str(params["expected_sha"]).lower(), "actual": mr.get("sha")}
            if "draft" in params and bool(mr.get("draft")) != bool(params.get("draft")):
                mismatches["draft"] = {"expected": bool(params.get("draft")), "actual": bool(mr.get("draft"))}
            if mismatches:
                raise TGitlabError(
                    "create_mr_readback_mismatch",
                    f"Created MR !{iid} readback does not match requested target/flags/SHA",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    details={"mr_url": mr.get("web_url"), "mismatches": mismatches},
                )
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "verified": True,
                "reconciled": True,
                "op_id": op_id,
                "command": "create-mr",
                "mr_url": mr.get("web_url"),
                "iid": iid,
                "next_actions": [],
            }, EXIT_OK
        return _not_observed(op_id, cmd, str(params.get("project") or ""))

    if cmd == "comment-line":
        ident = parse_mr_url(str(params.get("url") or ""))
        host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
        body = str(params.get("body") or "")
        pos_param = params.get("position") if isinstance(params.get("position"), dict) else None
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
            expected_sha = str(params.get("expected_sha") or "").lower()
            want_base_sha = ""
            want_start_sha = ""

        user = client.get(host, "/user")
        actor = str(user.get("username") or "") if isinstance(user, dict) else ""
        mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}") if expected_sha else {}
        mr_sha = str((mr or {}).get("sha") or "").lower()
        paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
        for disc in paged["items"]:
            for note in disc.get("notes") or []:
                pos = note.get("position") if isinstance(note, dict) else None
                if not isinstance(pos, dict):
                    continue
                note_author = (note.get("author") or {}).get("username") if isinstance(note.get("author"), dict) else None
                actor_ok = (not actor) or (note_author == actor)
                pos_head = str(pos.get("head_sha") or "").lower()
                sha_ok = not expected_sha or (pos_head == expected_sha if pos_head else mr_sha == expected_sha)
                refs_ok = True
                old_ok = True
                if pos_param is not None:
                    if pos.get("base_sha") and str(pos["base_sha"]).lower() != want_base_sha:
                        refs_ok = False
                    if pos.get("start_sha") and str(pos["start_sha"]).lower() != want_start_sha:
                        refs_ok = False
                    if pos.get("old_path") is not None and _norm_path(str(pos["old_path"])) != want_old_path:
                        old_ok = False
                    if "old_line" in pos:
                        old_ok = old_ok and (pos["old_line"] == want_old_line)
                if (
                    actor_ok
                    and sha_ok
                    and refs_ok
                    and old_ok
                    and _norm_path(str(pos.get("new_path") or "")) == want_path
                    and pos.get("new_line") == want_line
                    and _norm(str(note.get("body") or "")) == _norm(body)
                ):
                    return {
                        "schema": SCHEMA_VERSION,
                        "ok": True,
                        "verified": True,
                        "reconciled": True,
                        "op_id": op_id,
                        "command": "comment-line",
                        "mr_url": canonical,
                        "discussion_id": disc.get("id"),
                        "note_id": note.get("id"),
                        "next_actions": [],
                    }, EXIT_OK
        if not paged["completeness"]["comprehensive"]:
            return {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "reconciled": True,
                "applied": None,
                "op_id": op_id,
                "command": "comment-line",
                "target": canonical,
                "error": {"code": "reconcile_incomplete", "message": "Discussion pagination incomplete during comment-line reconciliation"},
                "next_actions": [],
            }, EXIT_UNKNOWN_MUTATION
        return _not_observed(op_id, cmd, canonical)

    if cmd == "job-retry":
        return reconcile_job_retry(client, op_record)

    if cmd == "rebase":
        return reconcile_rebase_readback(client, op_record)

    raise TGitlabError(
        "reconcile_unsupported",
        f"Readback reconciliation not supported for command {cmd!r}",
        exit_code=EXIT_UNKNOWN_MUTATION,
    )


def _not_observed(op_id: str | None, cmd: str, target: str) -> tuple[dict[str, Any], int]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": False,
        "op_id": op_id,
        "command": cmd,
        "target": target,
        "error": {
            "code": "mutation_not_observed",
            "message": f"Readback confirms {cmd} has not landed on GitLab",
            "hint": f"Safe to invoke a fresh {cmd} with a new --op-id",
        },
        "next_actions": [],
    }, EXIT_UNKNOWN_MUTATION
