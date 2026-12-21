"""SHA-pinned approval submission and read-only recovery."""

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
    """Approve MR verifying active account AND reviewed --expected-sha; return both SHAs on drift."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    clean_sha = validate_sha(expected_sha)
    corporate = dp.corporate_approvals(host)

    if plan_only:
        endpoint = (f"POST {dp.approval_url(proj, iid)}/approvals" if corporate
                    else f"POST /projects/{proj}/merge_requests/{iid}/approve")
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "approve", "mr_url": canonical, "expected_sha": clean_sha, "endpoint": endpoint, "next_actions": []}, EXIT_OK

    user = client.get(host, "/user")
    if not isinstance(user, dict) or not user.get("username") or user.get("id") is None:
        raise TGitlabError("gitlab_user_unconfirmed", "Could not confirm active Lenovo GitLab user", exit_code=EXIT_BLOCKED)
    actor, gitlab_actor_id = str(user["username"]), int(user["id"])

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

    if corporate:
        devplatform_actor_id = dp.resolve_actor_id(client, actor)
        pre = dp.read_devplatform(client, proj, iid, clean_sha)
        if not _corporate_match(pre, actor, devplatform_actor_id):
            if on_before_post is not None:
                on_before_post({"approval_actor": actor, "approval_actor_id": devplatform_actor_id, "approval_sha": clean_sha})
            dp.post_approval(client, proj, iid, clean_sha, devplatform_actor_id)
        try:
            found_actor = dp.verify_corporate_approval(
                client, host, proj, iid, clean_sha, actor, devplatform_actor_id
            )
        except TGitlabError as exc:
            raise TGitlabError("approve_readback_unavailable", "Approval was submitted but pinned readback is unavailable", exit_code=EXIT_UNKNOWN_MUTATION, details={"reason": exc.code, **exc.details}, hint="Resume the original operation; do not repeat the approval") from None
        after_sha = clean_sha
    else:
        client.post(host, f"/projects/{proj}/merge_requests/{iid}/approve", {"sha": clean_sha})
        approvals = dp.read_approvals(client, host, proj, iid, clean_sha)
        found_actor = any(isinstance(e, dict) and isinstance(e.get("user"), dict) and (e["user"].get("id") == gitlab_actor_id or e["user"].get("username") == actor) for e in (approvals or {}).get("approved_by") or [])
    if not found_actor:
        raise TGitlabError("approve_readback_missing", f"Approval by {actor!r} missing on approvals readback", exit_code=EXIT_UNKNOWN_MUTATION)
    if not corporate:
        after_mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        after_sha = str((after_mr or {}).get("sha") or "").lower()
    if after_sha != clean_sha:
        raise TGitlabError("sha_mismatch", f"MR head moved during approval: expected {clean_sha}, observed {after_sha}", exit_code=EXIT_BLOCKED, details={"expected_sha": clean_sha, "observed_sha": after_sha}, next_actions=[{"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Read new MR changes", "args": {"url": canonical}}])
    result = {"schema": SCHEMA_VERSION, "ok": True, "verified": True, "command": "approve", "mr_url": canonical, "account": actor, "expected_sha": clean_sha, "observed_sha": after_sha, "next_actions": build_next_actions([{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect post-approval MR state", "args": {"url": canonical}}])}
    if corporate:
        result["account_id"] = devplatform_actor_id
    return result, EXIT_OK


def reconcile_approval(
    client: GitLabClient, *, params: dict[str, Any], pre_write: dict[str, Any],
    op_id: str | None,
) -> tuple[dict[str, Any], int]:
    """Recover the original approval without submitting a second mutation."""
    cmd = "approve"
    ident = parse_mr_url(str(params.get("url") or ""))
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    expected_sha = str(params.get("expected_sha") or "").lower()
    if dp.corporate_approvals(host):
        try:
            actor, actor_id = dp.original_approval_identity(pre_write, expected_sha)
            found_actor = dp.verify_corporate_approval(client, host, proj, iid, expected_sha, actor, actor_id)
        except TGitlabError as exc:
            code = exc.code if exc.code == "approve_identity_unavailable" else "approve_readback_unavailable"
            return _unknown_reconcile(op_id, cmd, canonical, code, "Pinned approval readback is unavailable", details={"reason": exc.code, **exc.details})
        if not found_actor:
            return _unknown_reconcile(op_id, cmd, canonical, "approve_readback_missing", "Original actor approval on the expected SHA is not observed; resume the original operation")
        observed_sha = expected_sha
    else:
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
        approvals = dp.read_approvals(client, host, proj, iid, expected_sha or observed_sha)
        found_actor = any(
            isinstance(e, dict)
            and isinstance(e.get("user"), dict)
            and (
                (bool(actor) and e["user"].get("username") == actor)
                or (actor_id is not None and e["user"].get("id") == actor_id)
            )
            for e in (approvals or {}).get("approved_by") or []
        )
    if found_actor:
        result = {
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
        }
        if dp.corporate_approvals(host):
            result["account_id"] = actor_id
        return result, EXIT_OK
    return _not_observed(op_id, cmd, canonical)
