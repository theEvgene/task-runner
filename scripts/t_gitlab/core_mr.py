"""Merge request lifecycle writes: create-mr, set-draft, close-mr, append-image."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import SCHEMA_VERSION
from .gitlab_client import GitLabClient, encode_project
from .models import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    redact_secrets,
    validate_branch,
    validate_host,
    validate_project_path,
    validate_sha,
)

DRAFT_PREFIX_RE = re.compile(
    r"^(?:\s*(?:\[\s*(?:draft|wip)\s*\]|\(\s*(?:draft|wip)\s*\)|(?:draft|wip)\s*:)\s*)+",
    re.I,
)


def _strip_draft_prefix(title: str) -> str:
    return DRAFT_PREFIX_RE.sub("", title or "").strip()


def _with_draft_prefix(title: str) -> str:
    clean = _strip_draft_prefix(title)
    return f"Draft: {clean}"


def _extract_remove_source(mr: dict[str, Any]) -> bool | None:
    if "force_remove_source_branch" in mr and mr["force_remove_source_branch"] is not None:
        return bool(mr["force_remove_source_branch"])
    if "remove_source_branch" in mr and mr["remove_source_branch"] is not None:
        return bool(mr["remove_source_branch"])
    return None


def _mr_snapshot(mr: dict[str, Any]) -> dict[str, Any]:
    return {
        "iid": mr.get("iid"),
        "url": mr.get("web_url"),
        "state": mr.get("state"),
        "draft": bool(mr.get("draft", False)),
        "title": mr.get("title"),
        "description": redact_secrets(str(mr.get("description") or "")),
        "source_branch": mr.get("source_branch"),
        "target_branch": mr.get("target_branch"),
        "sha": mr.get("sha"),
        "squash": mr.get("squash"),
        "remove_source_branch": _extract_remove_source(mr),
    }


def requested_description(params: dict[str, Any]) -> str | None:
    # Older operations recorded an empty string when no description was sent.
    return params.get("description") or ("" if params.get("explicit_empty_description") else None)


def created_mr_mismatches(mr: dict[str, Any], params: dict[str, Any], resolved_target: str | None) -> dict[str, Any]:
    want_source = params.get("source_branch")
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
    description = requested_description(params)
    if "description" not in params or (description is not None and mr.get("description") != description):
        mismatches["description"] = {"matches": False}
    return mismatches


def _compute_mr_differences(
    *,
    actual: dict[str, Any],
    requested_title: str,
    requested_description: str | None,
    requested_draft: bool,
    requested_sha: str,
    branch_sha: str,
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    if bool(actual.get("draft")) != bool(requested_draft):
        diffs.append({"field": "draft", "requested": bool(requested_draft), "actual": bool(actual.get("draft"))})
    expected_title = _with_draft_prefix(requested_title) if requested_draft else _strip_draft_prefix(requested_title)
    actual_title = str(actual.get("title") or "")
    if actual_title != expected_title and actual_title != requested_title:
        diffs.append({"field": "title", "requested": expected_title, "actual": actual_title})
    if requested_description is not None:
        actual_desc = actual.get("description")
        if actual_desc != requested_description:
            diffs.append({"field": "description", "requested": redact_secrets(requested_description),
                          "actual": redact_secrets(actual_desc) if isinstance(actual_desc, str) else None})
    if actual.get("squash") is not True:
        diffs.append({"field": "squash", "requested": True, "actual": actual.get("squash")})
    if actual.get("remove_source_branch") is not True:
        diffs.append({"field": "remove_source_branch", "requested": True, "actual": actual.get("remove_source_branch")})
    actual_sha = str(actual.get("sha") or "").lower()
    if actual_sha != requested_sha:
        diffs.append({"field": "sha", "requested": requested_sha, "actual": actual_sha, "branch_sha": branch_sha})
    return diffs


def create_mr(
    client: GitLabClient,
    *,
    host: str,
    project: str,
    source_branch: str,
    expected_sha: str,
    title: str,
    description: str | None = None,
    target_branch: str | None = None,
    draft: bool = False,
    plan_only: bool = False,
) -> tuple[dict[str, Any], int]:
    """Create Draft/Ready MR or report existing open MR with precise parameter differences."""
    clean_host = validate_host(host)
    clean_project = validate_project_path(project)
    clean_source = validate_branch(source_branch, "--source-branch")
    clean_sha = validate_sha(expected_sha)
    clean_title = (title or "").strip()
    if not clean_title:
        raise TGitlabError("empty_title", "MR title must be non-empty", exit_code=EXIT_INVALID)

    proj_enc = encode_project(clean_project)
    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "create-mr",
            "host": clean_host,
            "project": clean_project,
            "source_branch": clean_source,
            "target_branch": validate_branch(target_branch, "--target-branch") if target_branch else "<project default_branch>",
            "expected_sha": clean_sha,
            "draft": bool(draft),
            "squash": True,
            "remove_source_branch": True,
            "endpoint": f"POST /projects/{proj_enc}/merge_requests",
            "next_actions": [],
        }, EXIT_OK

    if target_branch:
        resolved_target = validate_branch(target_branch, "--target-branch")
    else:
        proj_info = client.get(clean_host, f"/projects/{proj_enc}")
        if not isinstance(proj_info, dict) or not proj_info.get("default_branch"):
            raise TGitlabError(
                "default_branch_unavailable",
                "Could not determine project default_branch from GitLab",
                exit_code=EXIT_BLOCKED,
            )
        resolved_target = str(proj_info["default_branch"])

    branch_enc = quote(clean_source, safe="")
    try:
        branch_info = client.get(clean_host, f"/projects/{proj_enc}/repository/branches/{branch_enc}")
    except TGitlabError as exc:
        if exc.code == "gitlab_not_found":
            raise TGitlabError(
                "source_branch_not_pushed",
                f"Source branch {clean_source!r} does not exist on remote {clean_host}/{clean_project}",
                exit_code=EXIT_BLOCKED,
                hint="Push the branch before creating the merge request",
            ) from exc
        raise
    branch_sha = str(((branch_info or {}).get("commit") or {}).get("id") or "").lower()
    if branch_sha != clean_sha:
        raise TGitlabError(
            "branch_sha_mismatch",
            f"Pushed branch {clean_source!r} is at {branch_sha}, expected {clean_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": clean_sha, "observed_sha": branch_sha},
        )

    query = (
        f"/projects/{proj_enc}/merge_requests?state=opened"
        f"&source_branch={quote(clean_source, safe='')}&target_branch={quote(resolved_target, safe='')}&per_page=100"
    )
    existing_list = client.get(clean_host, query)
    if isinstance(existing_list, list) and existing_list:
        existing_iid = existing_list[0].get("iid")
        actual_raw = client.get(clean_host, f"/projects/{proj_enc}/merge_requests/{existing_iid}")
        actual = _mr_snapshot(actual_raw)
        diffs = _compute_mr_differences(
            actual={**actual, "description": actual_raw.get("description")},
            requested_title=clean_title,
            requested_description=description,
            requested_draft=draft,
            requested_sha=clean_sha,
            branch_sha=branch_sha,
        )
        mr_url = parse_mr_url(
            str(actual.get("url") or f"https://{clean_host}/{clean_project}/-/merge_requests/{existing_iid}")
        )["url"]
        next_candidates = [
            {"kind": "overview", "command": f"t-gitlab overview --url {mr_url}", "reason": "Inspect existing MR status", "args": {"url": mr_url}}
        ]
        if any(d["field"] == "draft" for d in diffs):
            flag = "--draft" if draft else "--ready"
            next_candidates.append(
                {
                    "kind": "set_draft",
                    "command": f"t-gitlab set-draft --url {mr_url} {flag}",
                    "reason": "Align Draft/Ready state with requested flag",
                    "args": {"url": mr_url, "draft": bool(draft)},
                }
            )
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "command": "create-mr",
            "already_exists": True,
            "mr_url": mr_url,
            "mr": actual,
            "differences": diffs,
            "next_actions": build_next_actions(next_candidates),
        }, EXIT_OK

    req_title = _with_draft_prefix(clean_title) if draft else _strip_draft_prefix(clean_title)
    body: dict[str, Any] = {
        "source_branch": clean_source,
        "target_branch": resolved_target,
        "title": req_title,
        "squash": True,
        "remove_source_branch": True,
    }
    if description is not None:
        body["description"] = description

    created = client.post(clean_host, f"/projects/{proj_enc}/merge_requests", body)
    created_iid = created.get("iid") if isinstance(created, dict) else None
    if created_iid is None:
        raise TGitlabError("create_mr_unconfirmed", "POST merge_requests returned no IID", exit_code=EXIT_UNKNOWN_MUTATION)

    readback = client.get(clean_host, f"/projects/{proj_enc}/merge_requests/{created_iid}")
    snap = _mr_snapshot(readback)
    if (
        snap.get("squash") is not True
        or snap.get("remove_source_branch") is not True
        or bool(snap.get("draft")) != bool(draft)
        or snap.get("source_branch") != clean_source
        or snap.get("target_branch") != resolved_target
        or (description is not None and readback.get("description") != description)
        or str(snap.get("sha") or "").lower() != clean_sha
    ):
        raise TGitlabError(
            "create_mr_readback_mismatch",
            f"Created MR !{created_iid} readback did not match the requested flags, branches, SHA or description",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={
                "mr": snap,
                "expected": {
                    "source_branch": clean_source,
                    "target_branch": resolved_target,
                    "sha": clean_sha,
                    "draft": bool(draft),
                },
            },
        )
    mr_url = parse_mr_url(
        str(snap.get("url") or f"https://{clean_host}/{clean_project}/-/merge_requests/{created_iid}")
    )["url"]
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "already_exists": False,
        "command": "create-mr",
        "mr_url": mr_url,
        "mr": snap,
        "differences": [],
        "next_actions": build_next_actions(
            [
                {"kind": "overview", "command": f"t-gitlab overview --url {mr_url}", "reason": "Check pipeline and MR overview", "args": {"url": mr_url}},
                {"kind": "diff", "command": f"t-gitlab diff --url {mr_url}", "reason": "Inspect MR diff", "args": {"url": mr_url}},
            ]
        ),
    }, EXIT_OK


def set_draft(client: GitLabClient, *, mr_url: str, draft: bool, plan_only: bool = False) -> tuple[dict[str, Any], int]:
    """Toggle MR Draft <-> Ready via title prefix and verify via readback."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"

    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "set-draft",
            "mr_url": canonical,
            "draft": bool(draft),
            "endpoint": f"PUT {mr_path}",
            "next_actions": [],
        }, EXIT_OK

    current = client.get(host, mr_path)
    title = str((current or {}).get("title") or "")
    new_title = _with_draft_prefix(title) if draft else _strip_draft_prefix(title)

    client.put(host, mr_path, {"title": new_title})
    readback = client.get(host, mr_path)
    snap = _mr_snapshot(readback)
    if bool(snap.get("draft")) != bool(draft):
        raise TGitlabError(
            "set_draft_readback_mismatch",
            f"MR !{iid} readback draft={snap.get('draft')} does not match requested {draft}",
            exit_code=EXIT_UNKNOWN_MUTATION,
        )
    from . import mr_advisory

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "set-draft",
        "mr_url": canonical,
        "mr": snap,
        "next_actions": build_next_actions(
            [{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect updated MR overview", "args": {"url": canonical}}]
        ),
    }
    diagnostics = mr_advisory.collect(client, canonical, readback if isinstance(readback, dict) else None)
    if diagnostics is not None:
        payload["diagnostics"] = diagnostics
    return payload, EXIT_OK


def _validate_update_mr_snapshot(mr: Any) -> tuple[str, str] | None:
    """Ensure MR payload has explicit bool draft, str title, and present str|None description."""
    if not isinstance(mr, dict):
        return ("update_mr_incomplete_snapshot", "MR payload must be a JSON object")
    if not isinstance(mr.get("draft"), bool):
        return ("update_mr_incomplete_snapshot", "MR snapshot missing explicit boolean 'draft'")
    if not isinstance(mr.get("title"), str):
        return ("update_mr_incomplete_snapshot", "MR snapshot missing string 'title'")
    if "description" not in mr or (mr["description"] is not None and not isinstance(mr["description"], str)):
        return ("update_mr_incomplete_snapshot", "MR snapshot missing 'description' (string or null)")
    return None


def verify_update_mr_readback(
    rb_dict: dict[str, Any],
    *,
    iid: int | str,
    was_draft: bool,
    want_title: str | None,
    want_description: str | None,
    preserved_title: Any = None,
    preserved_description: Any = None,
) -> tuple[str, str] | None:
    """Verify MR readback matches requested updates and preserves draft and unrequested fields."""
    incomplete = _validate_update_mr_snapshot(rb_dict)
    if incomplete is not None:
        return incomplete
    snap = _mr_snapshot(rb_dict)
    if snap.get("draft") != was_draft:
        return (
            "update_mr_readback_mismatch",
            f"MR !{iid} readback draft={snap.get('draft')} does not preserve {was_draft}",
        )
    if want_title is not None:
        expected_title = _with_draft_prefix(want_title) if was_draft else _strip_draft_prefix(want_title)
        if rb_dict.get("title") != expected_title:
            return (
                "update_mr_readback_mismatch",
                f"MR !{iid} readback title does not match requested title",
            )
    elif rb_dict.get("title") != preserved_title:
        return (
            "update_mr_readback_mismatch",
            f"MR !{iid} title changed unexpectedly when not requested",
        )
    if want_description is not None:
        actual_description = "" if (want_description == "" and rb_dict.get("description") is None) else rb_dict.get("description")
        if actual_description != want_description:
            return (
                "update_mr_readback_mismatch",
                f"MR !{iid} readback description does not match requested description",
            )
    elif rb_dict.get("description") != preserved_description:
        return (
            "update_mr_readback_mismatch",
            f"MR !{iid} description changed unexpectedly when not requested",
        )
    return None


def update_mr(
    client: GitLabClient,
    *,
    mr_url: str,
    title: str | None = None,
    description: str | None = None,
    plan_only: bool = False,
    on_before_put: Any | None = None,
) -> tuple[dict[str, Any], int]:
    """Update requested MR title and/or description, preserving other fields and draft status."""
    if title is None and description is None:
        raise TGitlabError("missing_update_fields", "Pass at least one of --title or --description-file", exit_code=EXIT_INVALID)
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"

    if plan_only:
        planned_fields: dict[str, Any] = {}
        if title is not None:
            planned_fields["title"] = title
        if description is not None:
            planned_fields["description"] = description
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "update-mr",
            "mr_url": canonical,
            "endpoint": f"PUT {mr_path}",
            "fields": planned_fields,
            "next_actions": [],
        }, EXIT_OK

    current = client.get(host, mr_path)
    incomplete = _validate_update_mr_snapshot(current)
    if incomplete is not None:
        raise TGitlabError(incomplete[0], incomplete[1], exit_code=EXIT_INVALID)
    cur_dict = current
    if cur_dict.get("state") != "opened":
        raise TGitlabError(
            "mr_not_opened",
            f"MR !{iid} state is {cur_dict.get('state')!r}, expected 'opened'",
            exit_code=EXIT_INVALID,
        )
    was_draft = cur_dict["draft"]

    payload: dict[str, Any] = {}
    expected_title: str | None = None
    if title is not None:
        expected_title = _with_draft_prefix(title) if was_draft else _strip_draft_prefix(title)
        payload["title"] = expected_title
    if description is not None:
        payload["description"] = description

    if on_before_put is not None:
        pre_state: dict[str, Any] = {"was_draft": was_draft}
        if title is None:
            pre_state["preserved_title"] = cur_dict.get("title")
        if description is None:
            pre_state["preserved_description"] = cur_dict.get("description")
        on_before_put(pre_state)

    client.put(host, mr_path, payload)
    readback = client.get(host, mr_path)
    rb_dict = readback if isinstance(readback, dict) else {}
    snap = _mr_snapshot(rb_dict)

    mismatch = verify_update_mr_readback(
        rb_dict,
        iid=iid,
        was_draft=was_draft,
        want_title=title,
        want_description=description,
        preserved_title=cur_dict.get("title"),
        preserved_description=cur_dict.get("description"),
    )
    if mismatch is not None:
        raise TGitlabError(mismatch[0], mismatch[1], exit_code=EXIT_UNKNOWN_MUTATION)

    from . import mr_advisory

    diagnostics = mr_advisory.collect(client, ident["url"], rb_dict)
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "update-mr",
        "mr_url": canonical,
        "mr": snap,
        "diagnostics": diagnostics,
        "next_actions": build_next_actions(
            [{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect updated MR overview", "args": {"url": canonical}}]
        ),
    }, EXIT_OK


def close_mr(client: GitLabClient, *, mr_url: str, plan_only: bool = False) -> tuple[dict[str, Any], int]:
    """Close MR immediately (no second confirmation) and verify state=='closed'."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"
    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "close-mr",
            "mr_url": canonical,
            "endpoint": f"PUT {mr_path}",
            "next_actions": [],
        }, EXIT_OK

    client.put(host, mr_path, {"state_event": "close"})
    readback = client.get(host, mr_path)
    snap = _mr_snapshot(readback)
    if snap.get("state") != "closed":
        raise TGitlabError(
            "close_mr_readback_mismatch",
            f"MR !{iid} state is {snap.get('state')!r}, expected 'closed'",
            exit_code=EXIT_UNKNOWN_MUTATION,
        )
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "close-mr",
        "mr_url": canonical,
        "mr": snap,
        "next_actions": [],
    }, EXIT_OK


def prewrite_snapshot_append_image(client: GitLabClient, *, mr_url: str) -> dict[str, Any]:
    ident = parse_mr_url(mr_url)
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr, dict):
        return {"pre_description": ""}
    return {"pre_description": str(mr.get("description") or "")}


def append_image(
    client: GitLabClient,
    *,
    mr_url: str,
    image_file: str,
    alt: str | None = None,
    plan_only: bool = False,
    on_uploaded: Any | None = None,
) -> tuple[dict[str, Any], int]:
    """Upload image via /projects/:id/uploads and append markdown link to end of actual MR description."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    img_path = Path(image_file)
    if not img_path.is_file() or img_path.stat().st_size == 0:
        raise TGitlabError("image_unreadable", f"Image file missing or empty: {image_file}", exit_code=EXIT_INVALID)
    mr_path = f"/projects/{proj}/merge_requests/{iid}"

    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "append-image",
            "mr_url": canonical,
            "image_file": str(img_path),
            "endpoints": [f"POST /projects/{proj}/uploads", f"GET {mr_path}", f"PUT {mr_path}"],
            "next_actions": [],
        }, EXIT_OK

    uploaded = client.upload_file(host, proj, img_path)
    if not isinstance(uploaded, dict) or not (uploaded.get("markdown") or uploaded.get("url")):
        raise TGitlabError("upload_failed", "GitLab /uploads returned no markdown or url", exit_code=EXIT_UNKNOWN_MUTATION)
    upload_url = str(uploaded.get("url") or "")
    label = (alt or uploaded.get("alt") or img_path.stem).strip() or "image"
    markdown_snippet = f"![{label}]({upload_url})" if (alt or not uploaded.get("markdown")) else str(uploaded["markdown"])
    if on_uploaded is not None:
        on_uploaded({"upload_url": upload_url, "uploaded_markdown": markdown_snippet})

    # Fetch FRESH actual description immediately before writing so existing text is never dropped
    fresh = client.get(host, mr_path)
    actual_desc = str((fresh or {}).get("description") or "")
    new_desc = f"{actual_desc.rstrip()}\n\n{markdown_snippet}" if actual_desc.strip() else markdown_snippet

    client.put(host, mr_path, {"description": new_desc})
    readback = client.get(host, mr_path)
    rb_desc = str((readback or {}).get("description") or "")
    if not rb_desc.rstrip().endswith(markdown_snippet):
        raise TGitlabError(
            "append_image_readback_mismatch",
            "Readback MR description does not end with the appended image markdown",
            exit_code=EXIT_UNKNOWN_MUTATION,
        )
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "append-image",
        "mr_url": canonical,
        "markdown": markdown_snippet,
        "upload_url": upload_url,
        "description_length": len(rb_desc),
        "next_actions": build_next_actions(
            [{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect updated MR overview", "args": {"url": canonical}}]
        ),
    }, EXIT_OK
