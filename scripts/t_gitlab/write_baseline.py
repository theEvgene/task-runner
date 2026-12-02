"""Capture GitLab state used to reconcile interrupted review writes."""

from __future__ import annotations

from typing import Any

from .gitlab_client import GitLabClient
from .models import TGitlabError, parse_mr_url, valid_note_id


def reply_note_ids(discussion: dict) -> list[int] | None:
    notes = discussion.get("notes")
    if not isinstance(notes, list) or not notes or not all(isinstance(n, dict) and valid_note_id(n.get("id")) for n in notes):
        return None
    return [n["id"] for n in notes]


def prewrite_snapshot_reply(client: GitLabClient, *, mr_url: str, discussion_id: str) -> dict[str, Any]:
    ident = parse_mr_url(mr_url)
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    try:
        user = client.get(host, "/user")
        actor = str(user.get("username") or "") if isinstance(user, dict) else ""
        disc = client.get(host, f"/projects/{proj}/merge_requests/{iid}/discussions/{discussion_id}")
    except TGitlabError:
        return {"baseline_complete": False}
    if not actor or not isinstance(disc, dict) or disc.get("id") != discussion_id:
        return {"baseline_complete": False}
    notes = reply_note_ids(disc)
    if notes is None:
        return {"baseline_complete": False}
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
