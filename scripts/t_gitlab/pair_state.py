"""Read exact MR and live branch identities, without exporting description text."""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import quote

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]+\Z")
_DRAFT = re.compile(r"^(?:\s*(?:\[\s*(?:draft|wip)\s*\]|\(\s*(?:draft|wip)\s*\)|(?:draft|wip)\s*:)\s*)+", re.I)


class EvidenceError(ValueError):
    """The provider response cannot prove the requested identity."""


def _sha(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise EvidenceError("invalid_commit_sha")
    return value


def _branch(value):
    if (not isinstance(value, str) or not _BRANCH.fullmatch(value)
            or value == "HEAD" or value.startswith(("-", "/")) or value.endswith(("/", "."))
            or ".." in value or any(not part or part.startswith(".") or part.endswith(".lock")
                                    for part in value.split("/"))):
        raise EvidenceError("invalid_branch")
    return value


def field_digests(title, description, draft, *, gitlab=False):
    if not isinstance(title, str) or type(draft) is not bool:
        raise EvidenceError("metadata_unavailable")
    if description is not None and not isinstance(description, str):
        raise EvidenceError("metadata_unavailable")
    if gitlab and draft:
        title = _DRAFT.sub("", title).strip()
    return {"title_sha256": hashlib.sha256(title.encode("utf-8")).hexdigest(),
            "body_sha256": hashlib.sha256((description or "").encode("utf-8")).hexdigest(),
            "draft": draft}


def observe(client, ident):
    """Two independent reads of the MR and named refs; no PUT/POST."""
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    project_path = f"/projects/{project}"
    mr_path = f"{project_path}/merge_requests/{iid}"

    def read():
        owner = client.get(host, project_path)
        mr = client.get(host, mr_path)
        pid = owner.get("id") if isinstance(owner, dict) else None
        if (type(pid) is not int or pid <= 0 or owner.get("path_with_namespace") != ident["project"]
                or not isinstance(mr, dict) or type(mr.get("iid")) is not int or mr["iid"] != iid
                or mr.get("web_url") != ident["url"]
                or any(type(mr.get(key)) is not int or mr[key] != pid
                       for key in ("source_project_id", "target_project_id"))):
            raise EvidenceError("mr_identity_unproven")
        state = {"opened": "open", "merged": "merged"}.get(mr.get("state"))
        if state is None:
            raise EvidenceError("mr_state_unsupported")
        source, target = _branch(mr.get("source_branch")), _branch(mr.get("target_branch"))
        head = _sha(mr.get("sha"))
        if source == target:
            raise EvidenceError("same_source_target")

        def tip(branch, missing=False):
            try:
                value = client.get(host, f"{project_path}/repository/branches/{quote(branch, safe='')}")
            except Exception as error:
                details = getattr(error, "details", {})
                if missing and isinstance(details, dict) and details.get("http_status") == 404:
                    return None
                raise
            if not isinstance(value, dict) or value.get("name") != branch or not isinstance(value.get("commit"), dict):
                raise EvidenceError("branch_identity_unproven")
            return _sha(value["commit"].get("id"))

        source_sha, target_sha = tip(source, state == "merged"), tip(target)
        if state == "open" and source_sha != head:
            raise EvidenceError("mr_head_drift")
        merge_sha = None
        if state == "merged":
            merge_sha = _sha(mr.get("merge_commit_sha") or mr.get("squash_commit_sha"))
        if "description" not in mr:
            raise EvidenceError("metadata_unavailable")
        return {"url": ident["url"], "number": iid, "project": ident["project"], "project_id": pid,
                "state": state, "source_branch": source, "target_branch": target, "head_sha": head,
                "source_sha": source_sha, "target_sha": target_sha, "merge_sha": merge_sha,
                **field_digests(mr.get("title"), mr["description"], mr.get("draft"), gitlab=True)}

    before, after = read(), read()
    if before != after:
        raise EvidenceError("mr_snapshot_changed")
    return after


def snapshot_digest(snapshot):
    """Bind the complete redacted pair observation to a guarded native merge."""
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def pair_state(client, url):
    from .models import EXIT_BLOCKED, EXIT_OK, TGitlabError, parse_mr_url

    ident = parse_mr_url(url)
    try:
        snapshot = observe(client, ident)
    except EvidenceError as error:
        raise TGitlabError("pair_state_unproven", "Cannot prove exact MR and branch identities",
                           exit_code=EXIT_BLOCKED, details={"reason": str(error)}) from error
    return {"schema": "t-gitlab-pair-state/1", "ok": True, "command": "source-identity", "pair_state": True,
            "mr_url": ident["url"], "snapshot": snapshot, "next_actions": []}, EXIT_OK
