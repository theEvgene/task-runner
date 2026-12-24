"""SHA-pinned DevPlatform approval submission and read-only recovery."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import SCHEMA_VERSION, devplatform as dp
from .models import (
    EXIT_BLOCKED, EXIT_OK, EXIT_UNKNOWN_MUTATION,
    TGitlabError, build_next_actions, parse_mr_url, validate_sha,
)
from .reconcile_result import _not_observed, _unknown_reconcile

if TYPE_CHECKING:
    from .gitlab_client import GitLabClient


def _corporate_match(approvals: dict[str, Any], actor: str, actor_id: str) -> bool:
    entries = approvals.get("approved_by") if isinstance(approvals, dict) else None
    return any(
        isinstance(entry, dict)
        and isinstance(entry.get("user"), dict)
        and entry["user"].get("username") == actor
        and entry["user"].get("id") == actor_id
        for entry in (entries if isinstance(entries, list) else [])
    )


def approve_mr(client: GitLabClient, *, mr_url: str, expected_sha: str, plan_only: bool = False,
               on_before_post: Any | None = None) -> tuple[dict[str, Any], int]:
    """Approve the corporate MR via pinned DevPlatform identity, never native GitLab."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    clean_sha = validate_sha(expected_sha)
    dp.require_corporate_host(host)
    endpoint = f"POST {dp.approval_url(proj, iid)}/approvals"

    if plan_only:
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "approve", "mr_url": canonical, "expected_sha": clean_sha, "endpoint": endpoint, "next_actions": []}, EXIT_OK

    user = client.get(host, "/user")
    if not isinstance(user, dict) or not user.get("username") or user.get("id") is None:
        raise TGitlabError("gitlab_user_unconfirmed", "Could not confirm active Lenovo GitLab user", exit_code=EXIT_BLOCKED)
    actor = str(user["username"])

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

    devplatform_actor_id = dp.resolve_actor_id(client, actor, proj, iid, clean_sha)
    pre = dp.read_devplatform(client, proj, iid, clean_sha)
    if not _corporate_match(pre, actor, devplatform_actor_id):
        if on_before_post is not None:
            on_before_post({"approval_actor": actor, "approval_actor_id": devplatform_actor_id, "approval_sha": clean_sha})
        dp.post_approval(client, proj, iid, clean_sha, devplatform_actor_id)
    readback: dict[str, Any] = {}
    try:
        found_actor = dp.verify_corporate_approval(
            client, host, proj, iid, clean_sha, actor, devplatform_actor_id, output=readback
        )
    except TGitlabError as exc:
        raise TGitlabError("approve_readback_unavailable", "Approval was submitted but pinned readback is unavailable", exit_code=EXIT_UNKNOWN_MUTATION, details={"reason": exc.code, **exc.details}, hint="Resume the original operation; do not repeat the approval") from None
    if not found_actor:
        raise TGitlabError("approve_readback_missing", f"Approval by {actor!r} missing on approvals readback", exit_code=EXIT_UNKNOWN_MUTATION)
    from . import mr_advisory

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION, "ok": True, "verified": True, "command": "approve",
        "mr_url": canonical, "account": actor, "account_id": devplatform_actor_id,
        "expected_sha": clean_sha, "observed_sha": clean_sha,
        "next_actions": build_next_actions([{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect post-approval MR state", "args": {"url": canonical}}]),
    }
    diagnostics = mr_advisory.collect(
        client,
        canonical,
        readback.get("mr") if isinstance(readback.get("mr"), dict) else (mr if isinstance(mr, dict) else None),
        approvals=readback.get("approvals"),
    )
    if diagnostics is not None:
        payload["diagnostics"] = diagnostics
    return payload, EXIT_OK


def reconcile_approval(
    client: GitLabClient, *, params: dict[str, Any], pre_write: dict[str, Any],
    op_id: str | None,
) -> tuple[dict[str, Any], int]:
    """Recover the original DevPlatform approval without submitting a mutation."""
    cmd = "approve"
    ident = parse_mr_url(str(params.get("url") or ""))
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    dp.require_corporate_host(host)
    expected_sha = str(params.get("expected_sha") or "").lower()
    try:
        actor, actor_id = dp.original_approval_identity(pre_write, expected_sha)
        found_actor = dp.verify_corporate_approval(client, host, proj, iid, expected_sha, actor, actor_id)
    except TGitlabError as exc:
        code = exc.code if exc.code == "approve_identity_unavailable" else "approve_readback_unavailable"
        return _unknown_reconcile(op_id, cmd, canonical, code, "Pinned approval readback is unavailable", details={"reason": exc.code, **exc.details})
    if not found_actor:
        return _unknown_reconcile(op_id, cmd, canonical, "approve_readback_missing", "Original actor approval on the expected SHA is not observed; resume the original operation")
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "reconciled": True,
        "op_id": op_id,
        "command": "approve",
        "mr_url": canonical,
        "account": actor,
        "account_id": actor_id,
        "expected_sha": expected_sha,
        "observed_sha": expected_sha,
        "next_actions": [],
    }, EXIT_OK
