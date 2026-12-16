"""Fresh preflight and guarded mutation verification for auto-merge."""

from __future__ import annotations

from typing import Any

from .auto_provider_reads import (
    _error,
    config_values,
    inspect,
    read_thread_snapshot,
)
from .core_merge import merge_mr
from .core_rebase import rebase_mr
from .core_write import resolve_discussion
from .gitlab_client import GitLabClient
from .models import EXIT_UNKNOWN_MUTATION, SHA_RE, TGitlabError, parse_mr_url
from .remediation_guard import discussion_digest


def preflight(fresh: dict[str, Any], snapshot: Any, cfg: dict[str, Any], action: str) -> None:
    if not isinstance(snapshot, dict):
        raise _error("auto_snapshot_invalid", "Snapshot is required before mutation", mutation_attempted=False)
    expected_sha = snapshot.get("sha")
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha.lower()):
        raise _error("auto_snapshot_invalid", "Snapshot SHA is invalid", mutation_attempted=False)
    if str(fresh.get("sha") or "").lower() != expected_sha.lower():
        raise _error(
            "auto_head_drift",
            "MR head SHA changed before mutation",
            mutation_attempted=False,
            expected_sha=expected_sha,
            observed_sha=fresh.get("sha"),
        )
    if fresh.get("target_branch") != cfg["target_branch"]:
        raise _error(
            "auto_target_drift",
            "MR target branch does not match the configured target",
            mutation_attempted=False,
            expected_target=cfg["target_branch"],
            observed_target=fresh.get("target_branch"),
        )
    if snapshot.get("target_branch") is not None and snapshot.get("target_branch") != fresh.get("target_branch"):
        raise _error("auto_target_drift", "MR target branch changed since snapshot", mutation_attempted=False)
    snap_threads = snapshot.get("threads")
    if not isinstance(snap_threads, dict) or fresh.get("threads") != snap_threads:
        raise _error("auto_threads_changed", "Resolvable discussion threads changed before mutation", mutation_attempted=False)
    if action == "merge" and fresh.get("merged") is True:
        return
    if fresh.get("eligible") is not True:
        raise _error("auto_not_eligible", "MR is not eligible for automated mutation", mutation_attempted=False)
    if fresh.get("approved") is not True:
        raise _error(
            "auto_not_ready",
            "MR is not approved for automated mutation",
            mutation_attempted=False,
            failed=["approved"],
        )
    if action == "rebase" and not (snapshot.get("need_rebase") is True and fresh.get("need_rebase") is True):
        raise _error("auto_rebase_not_needed", "MR no longer needs an automated rebase", mutation_attempted=False)


def discussion_notes(disc: Any, discussion_id: str, expected_digest: str) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(disc, dict) or disc.get("id") != discussion_id:
        raise _error("auto_thread_changed", "Discussion identity changed", mutation_attempted=False, discussion_id=discussion_id)
    try:
        digest = discussion_digest(disc)
    except TGitlabError as exc:
        raise _error(
            "auto_thread_changed",
            "Discussion content is unreadable or changed",
            mutation_attempted=False,
            discussion_id=discussion_id,
        ) from exc
    if digest != expected_digest:
        raise _error("auto_thread_changed", "Discussion content changed before mutation", mutation_attempted=False, discussion_id=discussion_id)
    notes = [n for n in disc.get("notes") or [] if isinstance(n, dict) and n.get("resolvable") is True]
    if not notes or any(type(n.get("resolved")) is not bool for n in notes):
        raise _error("auto_thread_changed", "Discussion resolvable state is incomplete", mutation_attempted=False, discussion_id=discussion_id)
    return notes, any(n["resolved"] is False for n in notes)


def verify_mr_readback(client: GitLabClient, host: str, project: str, iid: int, sha: str, cfg: dict[str, Any]) -> None:
    mr = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if (
        not isinstance(mr, dict)
        or mr.get("state") != "opened"
        or str(mr.get("sha") or "").lower() != sha
        or str(mr.get("target_branch") or "") != cfg["target_branch"]
    ):
        raise _error(
            "auto_readback_unverified",
            "MR readback did not match the verified head and target",
            exit_code=EXIT_UNKNOWN_MUTATION,
            mutation_attempted=True,
        )


def _verify_rebase(client: GitLabClient, url: str, cfg: dict[str, Any], fresh: dict[str, Any]) -> bool:
    ident = parse_mr_url(url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    result, code = rebase_mr(client, mr_url=url, expected_sha=fresh["sha"])
    if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
        raise _error("auto_rebase_unverified", "Rebase was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    observed = result.get("observed_source_sha")
    if not isinstance(observed, str) or not SHA_RE.fullmatch(observed.lower()):
        raise _error("auto_rebase_unverified", "Rebase result lacks a verified source SHA", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    if result.get("rebased") is True and observed.lower() == fresh["sha"]:
        raise _error("auto_rebase_unverified", "Rebase reported no source head change", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if (
        not isinstance(after, dict)
        or after.get("state") != "opened"
        or str(after.get("target_branch") or "") != cfg["target_branch"]
        or str(after.get("sha") or "").lower() != observed.lower()
        or bool(after.get("has_conflicts"))
        or after.get("merge_error")
        or after.get("rebase_in_progress") is True
    ):
        raise _error("auto_rebase_unverified", "Rebase readback did not verify MR state", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    return True


def _verify_resolve(
    client: GitLabClient,
    url: str,
    cfg: dict[str, Any],
    fresh: dict[str, Any],
    snapshot: dict[str, Any],
    discussion_id: Any,
) -> bool:
    ident = parse_mr_url(url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    if not isinstance(discussion_id, str) or not discussion_id.strip() or "/" in discussion_id or "?" in discussion_id:
        raise _error("invalid_discussion_id", "A valid discussion_id is required", mutation_attempted=False)
    discussion_id = discussion_id.strip()
    snap_threads = snapshot["threads"]
    if discussion_id not in fresh["threads"] or snap_threads.get(discussion_id) != fresh["threads"].get(discussion_id):
        raise _error(
            "auto_thread_changed",
            "Selected discussion is not in the verified snapshot",
            mutation_attempted=False,
            discussion_id=discussion_id,
        )
    expected_digest = fresh["threads"][discussion_id]
    before = read_thread_snapshot(client, host, project, iid)
    if before["open"] != fresh["threads"] or before["open"].get(discussion_id) != expected_digest:
        raise _error(
            "auto_threads_changed",
            "Resolvable threads changed before resolution",
            mutation_attempted=False,
            discussion_id=discussion_id,
        )
    disc_path = f"/projects/{project}/merge_requests/{iid}/discussions/{discussion_id}"
    pre_disc = client.get(host, disc_path)
    _, unresolved = discussion_notes(pre_disc, discussion_id, expected_digest)
    if not unresolved:
        raise _error(
            "auto_threads_changed",
            "Discussion was already resolved before mutation",
            mutation_attempted=False,
            discussion_id=discussion_id,
        )
    result, code = resolve_discussion(
        client,
        mr_url=url,
        discussion_id=discussion_id,
        resolved=True,
        plan_only=False,
        require_approval=False,
    )
    if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
        raise _error("auto_resolve_unverified", "Discussion resolution was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    after_disc = client.get(host, disc_path)
    try:
        _, still_unresolved = discussion_notes(after_disc, discussion_id, expected_digest)
    except TGitlabError as exc:
        if exc.code in ("auto_thread_changed", "auto_threads_changed"):
            raise _error(
                "auto_threads_changed",
                "Discussion changed during resolution",
                exit_code=EXIT_UNKNOWN_MUTATION,
                mutation_attempted=True,
                discussion_id=discussion_id,
            ) from exc
        raise
    if still_unresolved:
        raise _error("auto_resolve_unverified", "Discussion remains unresolved after readback", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    after = read_thread_snapshot(client, host, project, iid)
    expected_open = {k: v for k, v in before["open"].items() if k != discussion_id}
    if after["all"] != before["all"] or after["open"] != expected_open:
        raise _error(
            "auto_threads_changed",
            "Concurrent thread change during resolution",
            exit_code=EXIT_UNKNOWN_MUTATION,
            mutation_attempted=True,
            discussion_id=discussion_id,
        )
    verify_mr_readback(client, host, project, iid, fresh["sha"], cfg)
    return True


def _verify_merge(client: GitLabClient, url: str, cfg: dict[str, Any], fresh: dict[str, Any]) -> bool:
    ident = parse_mr_url(url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    if fresh.get("merged") is True:
        return True
    missing = [key for key in ("eligible", "approved", "ci_passed", "mergeable") if fresh.get(key) is not True]
    if missing:
        raise _error("auto_not_ready", "MR is not ready for automated merge", mutation_attempted=False, failed=missing)
    now = read_thread_snapshot(client, host, project, iid)
    if now["open"] != fresh["threads"]:
        raise _error("auto_threads_changed", "Resolvable discussion threads changed before merge", mutation_attempted=False)
    if now["open"]:
        raise _error(
            "auto_threads_unresolved",
            "Unresolved resolvable discussions remain before merge",
            mutation_attempted=False,
            discussions=sorted(now["open"]),
        )
    result, code = merge_mr(
        client,
        mr_url=url,
        expected_sha=fresh["sha"],
        squash=True,
        remove_source_branch=False,
    )
    if code != 0 or not isinstance(result, dict) or result.get("ok") is not True or result.get("verified") is not True:
        raise _error("auto_merge_unverified", "Merge was not verified", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if not isinstance(after, dict) or after.get("state") != "merged" or str(after.get("sha") or "").lower() != fresh["sha"]:
        raise _error("auto_merge_unverified", "Merge readback did not confirm the merged state", exit_code=EXIT_UNKNOWN_MUTATION, mutation_attempted=True)
    return True


def perform(
    client: GitLabClient,
    action: str,
    url: str,
    config: dict[str, Any],
    snapshot: dict[str, Any],
    discussion_id: str | None = None,
) -> bool:
    cfg = config_values(config)
    raw = config if isinstance(config, dict) else {}
    if raw.get("observe_only") is True:
        raise _error("auto_observe_only", "observe_only mode forbids mutations", mutation_attempted=False)
    if raw.get("enabled") is False:
        raise _error("auto_disabled", "Auto-merge is disabled", mutation_attempted=False)
    if action not in ("rebase", "resolve", "merge"):
        raise _error("auto_action_invalid", f"Unsupported auto action: {action!r}", mutation_attempted=False)
    if action == "resolve" and raw.get("resolve_discussions") is not True:
        raise _error(
            "auto_resolve_not_enabled",
            "Discussion resolution requires explicit resolve_discussions opt-in",
            mutation_attempted=False,
        )
    ident = parse_mr_url(url)
    if ident["host"] != cfg["host"] or ident["project"] != cfg["project"]:
        raise _error("auto_scope_violation", "MR URL is outside the configured host/project", mutation_attempted=False)
    fresh = inspect(client, url, cfg)
    preflight(fresh, snapshot, cfg, action)
    if action == "rebase":
        return _verify_rebase(client, url, cfg, fresh)
    if action == "resolve":
        return _verify_resolve(client, url, cfg, fresh, snapshot, discussion_id)
    return _verify_merge(client, url, cfg, fresh)
