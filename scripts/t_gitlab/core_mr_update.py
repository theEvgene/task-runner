"""Merge request update helpers: update-mr and readback verification."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .gitlab_client import GitLabClient
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
)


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
    from .core_mr import _mr_snapshot, _strip_draft_prefix, _with_draft_prefix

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
    from .core_mr import _mr_snapshot, _strip_draft_prefix, _with_draft_prefix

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
