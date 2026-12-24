"""Merge request rebase onto latest target tip with ancestry, branch-name, drift, and conflict checks (AC11)."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from . import SCHEMA_VERSION
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    redact_secrets,
    validate_sha,
)


def _fetch_branch_sha(client: GitLabClient, host: str, proj: str, branch: str, *, required: bool = True) -> str | None:
    enc = quote(branch, safe="")
    try:
        info = client.get(host, f"/projects/{proj}/repository/branches/{enc}")
    except TGitlabError as exc:
        if not required and exc.code == "gitlab_not_found":
            return None
        if exc.code == "gitlab_not_found":
            raise TGitlabError(
                "branch_not_found",
                f"Branch {branch!r} was not found on remote {host}",
                exit_code=EXIT_BLOCKED,
            ) from exc
        raise
    sha = str(((info or {}).get("commit") or {}).get("id") or "").lower()
    if required and not sha:
        raise TGitlabError("branch_sha_unavailable", f"Commit SHA unavailable for branch {branch!r}", exit_code=EXIT_BLOCKED)
    return sha or None


def _is_ancestor(client: GitLabClient, host: str, proj: str, ancestor_sha: str, descendant_sha: str) -> bool:
    """Verify ancestor_sha is reachable from descendant_sha via GitLab merge_base or compare."""
    anc = ancestor_sha.lower()
    desc = descendant_sha.lower()
    if anc == desc:
        return True
    try:
        mb = client.get(host, f"/projects/{proj}/repository/merge_base?refs[]={anc}&refs[]={desc}")
        if isinstance(mb, dict) and mb.get("id"):
            return str(mb["id"]).lower() == anc
    except TGitlabError as exc:
        if exc.code != "gitlab_not_found":
            raise
    try:
        cmp_res = client.get(host, f"/projects/{proj}/repository/compare?from={desc}&to={anc}")
        if isinstance(cmp_res, dict):
            if cmp_res.get("compare_timeout") or cmp_res.get("overflow") or cmp_res.get("timed_out"):
                raise TGitlabError(
                    "ancestry_unverifiable",
                    f"Compare timed out or overflowed verifying ancestry {anc}..{desc}",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    details={"target_tip_sha": anc, "observed_source_sha": desc, "compare_timeout": cmp_res.get("compare_timeout"), "overflow": cmp_res.get("overflow")},
                )
            commits = cmp_res.get("commits")
            if isinstance(commits, list):
                return len(commits) == 0
    except TGitlabError as exc:
        if exc.code != "gitlab_not_found":
            raise
    raise TGitlabError(
        "ancestry_unverifiable",
        f"Could not verify whether target commit {anc} is an ancestor of source {desc}",
        exit_code=EXIT_UNKNOWN_MUTATION,
        details={"target_tip_sha": anc, "observed_source_sha": desc},
    )


def prewrite_snapshot_rebase(client: GitLabClient, *, mr_url: str) -> dict[str, Any]:
    """Capture MR branch names, source SHA, and current target branch tip before PUT /rebase."""
    ident = parse_mr_url(mr_url)
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}?include_rebase_in_progress=true")
    if not isinstance(mr, dict) or not mr.get("sha"):
        return {}
    src = str(mr.get("source_branch") or "")
    tgt = str(mr.get("target_branch") or "")
    tgt_sha = _fetch_branch_sha(client, host, proj, tgt, required=False) if tgt else None
    return {
        "source_branch": src,
        "target_branch": tgt,
        "pre_source_sha": str(mr["sha"]).lower(),
        "pre_target_tip_sha": tgt_sha,
    }


def _verify_rebase_state(
    client: GitLabClient,
    *,
    host: str,
    proj: str,
    iid: int,
    canonical: str,
    mr: dict[str, Any],
    expected_source_branch: str,
    expected_target_branch: str,
    pre_source_sha: str,
    pre_target_tip_sha: str | None,
    reconciled: bool,
    op_id: str | None,
) -> dict[str, Any]:
    obs_src_branch = str(mr.get("source_branch") or "")
    obs_tgt_branch = str(mr.get("target_branch") or "")
    if obs_src_branch != expected_source_branch or obs_tgt_branch != expected_target_branch:
        raise TGitlabError(
            "branch_name_drift",
            f"MR !{iid} branch names changed during rebase",
            exit_code=EXIT_BLOCKED,
            details={
                "expected_source_branch": expected_source_branch,
                "observed_source_branch": obs_src_branch,
                "expected_target_branch": expected_target_branch,
                "observed_target_branch": obs_tgt_branch,
            },
        )

    merge_err = str(mr.get("merge_error") or "").strip()
    if merge_err or bool(mr.get("has_conflicts")):
        raise TGitlabError(
            "rebase_conflict",
            f"Rebase failed with conflict: {redact_secrets(merge_err) or 'merge conflicts detected'}",
            exit_code=EXIT_CONFLICT,
            details={
                "source_branch": obs_src_branch,
                "target_branch": obs_tgt_branch,
                "observed_source_sha": str(mr.get("sha") or "").lower() or None,
                "merge_error": redact_secrets(merge_err) or None,
            },
        )

    if bool(mr.get("rebase_in_progress")):
        raise TGitlabError(
            "rebase_in_progress",
            f"GitLab asynchronous rebase for MR !{iid} is still in progress; do NOT resubmit",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint=f"Run `t-gitlab resume --op-id {op_id or '<op_id>'}` to poll readback safely",
            next_actions=[
                {
                    "kind": "resume",
                    "command": f"t-gitlab resume --op-id {op_id or '<op_id>'}",
                    "reason": "Poll asynchronous rebase completion without duplicate submission",
                    "args": {"op_id": op_id} if op_id else {},
                }
            ],
            details={
                "source_branch": obs_src_branch,
                "target_branch": obs_tgt_branch,
                "pre_source_sha": pre_source_sha,
                "pre_target_tip_sha": pre_target_tip_sha,
            },
        )

    obs_source_sha = str(mr.get("sha") or "").lower()
    if not obs_source_sha:
        raise TGitlabError("mr_unavailable", f"MR !{iid} observed source SHA missing after rebase", exit_code=EXIT_UNKNOWN_MUTATION)

    remote_source_sha = _fetch_branch_sha(client, host, proj, obs_src_branch, required=False)
    if remote_source_sha and remote_source_sha != obs_source_sha:
        raise TGitlabError(
            "source_head_drift",
            f"Remote source branch {obs_src_branch!r} moved to {remote_source_sha}, MR sha is {obs_source_sha}",
            exit_code=EXIT_CONFLICT,
            details={"mr_sha": obs_source_sha, "branch_sha": remote_source_sha, "source_branch": obs_src_branch},
        )

    latest_target_sha = _fetch_branch_sha(client, host, proj, obs_tgt_branch, required=True)
    assert latest_target_sha is not None
    ancestry_latest = _is_ancestor(client, host, proj, latest_target_sha, obs_source_sha)
    if not ancestry_latest:
        if pre_target_tip_sha and latest_target_sha != pre_target_tip_sha and _is_ancestor(client, host, proj, pre_target_tip_sha, obs_source_sha):
            raise TGitlabError(
                "target_branch_drifted",
                f"Target branch {obs_tgt_branch!r} advanced to {latest_target_sha} after rebase onto {pre_target_tip_sha}",
                exit_code=EXIT_CONFLICT,
                details={
                    "pre_target_tip_sha": pre_target_tip_sha,
                    "latest_target_tip_sha": latest_target_sha,
                    "observed_source_sha": obs_source_sha,
                },
                next_actions=[
                    {
                        "kind": "rebase",
                        "command": f"t-gitlab rebase --url {canonical} --expected-sha {obs_source_sha}",
                        "reason": "Rebase again onto new target branch tip",
                        "args": {"url": canonical, "expected_sha": obs_source_sha},
                    }
                ],
            )
        raise TGitlabError(
            "rebase_ancestry_unverified",
            f"Target branch tip {latest_target_sha} is not an ancestor of MR head {obs_source_sha}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"target_tip_sha": latest_target_sha, "observed_source_sha": obs_source_sha},
        )

    if pre_source_sha and obs_source_sha == pre_source_sha:
        raise TGitlabError(
            "rebase_head_unchanged",
            f"Rebase completed but MR source SHA stayed at {obs_source_sha}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"pre_source_sha": pre_source_sha, "observed_source_sha": obs_source_sha, "target_tip_sha": latest_target_sha},
        )

    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "rebase",
        "mr_url": canonical,
        "rebased": True,
        "already_up_to_date": False,
        "ancestry_verified": True,
        "source_branch": obs_src_branch,
        "target_branch": obs_tgt_branch,
        "pre_source_sha": pre_source_sha,
        "observed_source_sha": obs_source_sha,
        "pre_target_tip_sha": pre_target_tip_sha,
        "target_tip_sha": latest_target_sha,
        "next_actions": build_next_actions(
            [
                {"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Check updated MR pipeline for rebased commit", "args": {"url": canonical}},
                {"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Review rebased MR diff", "args": {"url": canonical}},
            ]
        ),
    }
    if reconciled:
        payload["reconciled"] = True
    return payload


def rebase_mr(
    client: GitLabClient,
    *,
    mr_url: str,
    expected_sha: str | None = None,
    plan_only: bool = False,
    pre_write: dict[str, Any] | None = None,
    op_id: str | None = None,
    max_polls: int = 5,
) -> tuple[dict[str, Any], int]:
    """Rebase MR onto latest tip of its existing target branch with async verification."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"
    clean_expected = validate_sha(expected_sha) if expected_sha else None

    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "rebase",
            "mr_url": canonical,
            "expected_sha": clean_expected,
            "endpoints": [
                f"GET {mr_path}?include_rebase_in_progress=true",
                f"GET /projects/{proj}/repository/branches/<target_branch>",
                f"PUT {mr_path}/rebase",
                f"GET /projects/{proj}/repository/merge_base",
            ],
            "next_actions": [],
        }, EXIT_OK

    mr = client.get(host, f"{mr_path}?include_rebase_in_progress=true")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"Merge request !{iid} metadata or SHA unavailable", exit_code=EXIT_BLOCKED)

    src_branch = str(mr.get("source_branch") or "")
    tgt_branch = str(mr.get("target_branch") or "")
    pre_source_sha = str(mr["sha"]).lower()
    if not src_branch or not tgt_branch:
        raise TGitlabError("mr_branches_unavailable", f"MR !{iid} source or target branch missing", exit_code=EXIT_BLOCKED)

    if clean_expected and pre_source_sha != clean_expected:
        raise TGitlabError(
            "sha_mismatch",
            f"MR head SHA changed before rebase: expected {clean_expected}, observed {pre_source_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": clean_expected, "observed_sha": pre_source_sha},
            next_actions=[
                {"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Inspect updated MR changes", "args": {"url": canonical}},
                {"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect MR status", "args": {"url": canonical}},
            ],
        )

    if mr.get("state") != "opened":
        raise TGitlabError("mr_not_open", f"Cannot rebase MR !{iid} in state {mr.get('state')!r}", exit_code=EXIT_CONFLICT)

    target_tip_sha = _fetch_branch_sha(client, host, proj, tgt_branch, required=True)
    assert target_tip_sha is not None
    if isinstance(pre_write, dict):
        pre_write.update(
            {
                "source_branch": src_branch,
                "target_branch": tgt_branch,
                "pre_source_sha": pre_source_sha,
                "pre_target_tip_sha": target_tip_sha,
            }
        )

    if bool(mr.get("rebase_in_progress")):
        # Already in flight -> never send duplicate PUT /rebase
        res = _verify_rebase_state(
            client,
            host=host,
            proj=proj,
            iid=iid,
            canonical=canonical,
            mr=mr,
            expected_source_branch=src_branch,
            expected_target_branch=tgt_branch,
            pre_source_sha=pre_source_sha,
            pre_target_tip_sha=target_tip_sha,
            reconciled=True,
            op_id=op_id,
        )
        return res, EXIT_OK

    if mr.get("merge_error") or bool(mr.get("has_conflicts")):
        raise TGitlabError(
            "rebase_conflict",
            f"MR !{iid} has conflicts and cannot rebase cleanly",
            exit_code=EXIT_CONFLICT,
            details={"source_branch": src_branch, "target_branch": tgt_branch, "merge_error": mr.get("merge_error")},
        )

    if _is_ancestor(client, host, proj, target_tip_sha, pre_source_sha):
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "verified": True,
            "command": "rebase",
            "mr_url": canonical,
            "rebased": False,
            "already_up_to_date": True,
            "ancestry_verified": True,
            "source_branch": src_branch,
            "target_branch": tgt_branch,
            "pre_source_sha": pre_source_sha,
            "observed_source_sha": pre_source_sha,
            "target_tip_sha": target_tip_sha,
            "next_actions": build_next_actions(
                [{"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "Inspect MR overview", "args": {"url": canonical}}]
            ),
        }, EXIT_OK

    try:
        client.put(host, f"{mr_path}/rebase", {})
    except TGitlabError as put_err:
        if put_err.code == "gitlab_conflict":
            raise TGitlabError(
                "rebase_conflict",
                put_err.message,
                exit_code=EXIT_CONFLICT,
                details={"source_branch": src_branch, "target_branch": tgt_branch, **(put_err.details or {})},
            ) from put_err
        raise

    cur = mr
    poll_sleep = 0.0 if client._runner is not None else 1.0
    for _ in range(max(1, max_polls)):
        cur = client.get(host, f"{mr_path}?include_rebase_in_progress=true")
        if not isinstance(cur, dict):
            raise TGitlabError("mr_unavailable", f"MR !{iid} unreadable while polling rebase", exit_code=EXIT_UNKNOWN_MUTATION)
        if not bool(cur.get("rebase_in_progress")) or cur.get("merge_error") or bool(cur.get("has_conflicts")):
            break
        if poll_sleep > 0:
            time.sleep(poll_sleep)

    result = _verify_rebase_state(
        client,
        host=host,
        proj=proj,
        iid=iid,
        canonical=canonical,
        mr=cur,
        expected_source_branch=src_branch,
        expected_target_branch=tgt_branch,
        pre_source_sha=pre_source_sha,
        pre_target_tip_sha=target_tip_sha,
        reconciled=False,
        op_id=op_id,
    )
    from . import mr_advisory

    diagnostics = mr_advisory.collect(client, canonical, cur if isinstance(cur, dict) else None)
    if diagnostics is not None:
        result["diagnostics"] = diagnostics
    return result, EXIT_OK


def reconcile_rebase_readback(client: GitLabClient, op_record: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Read-only reconciliation for an interrupted or async-pending rebase operation."""
    params = op_record.get("params") or {}
    pre = op_record.get("pre_write") or {}
    op_id = op_record.get("op_id")
    ident = parse_mr_url(str(params.get("url") or ""))
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}?include_rebase_in_progress=true")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} unavailable during rebase reconciliation", exit_code=EXIT_UNKNOWN_MUTATION)

    exp_src = str(pre.get("source_branch") or mr.get("source_branch") or "")
    exp_tgt = str(pre.get("target_branch") or mr.get("target_branch") or "")
    pre_src_sha = str(pre.get("pre_source_sha") or params.get("expected_sha") or "").lower()
    pre_tgt_sha = pre.get("pre_target_tip_sha")

    if bool(mr.get("rebase_in_progress")) or mr.get("merge_error") or bool(mr.get("has_conflicts")) or (
        str(mr.get("source_branch") or "") != exp_src or str(mr.get("target_branch") or "") != exp_tgt
    ):
        res = _verify_rebase_state(
            client,
            host=host,
            proj=proj,
            iid=iid,
            canonical=canonical,
            mr=mr,
            expected_source_branch=exp_src,
            expected_target_branch=exp_tgt,
            pre_source_sha=pre_src_sha,
            pre_target_tip_sha=pre_tgt_sha,
            reconciled=True,
            op_id=op_id,
        )
        return res, EXIT_OK

    obs_sha = str(mr["sha"]).lower()
    if pre_src_sha and obs_sha == pre_src_sha:
        # Check if already up to date with target branch; otherwise PUT may never have landed
        tgt_tip = _fetch_branch_sha(client, host, proj, exp_tgt, required=True)
        assert tgt_tip is not None
        if not _is_ancestor(client, host, proj, tgt_tip, obs_sha):
            return {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "reconciled": True,
                "applied": False,
                "op_id": op_id,
                "command": "rebase",
                "target": canonical,
                "error": {
                    "code": "mutation_not_observed",
                    "message": "Readback confirms rebase has not landed on GitLab",
                    "hint": "Safe to invoke a fresh rebase with a new --op-id",
                },
                "next_actions": [],
            }, EXIT_UNKNOWN_MUTATION

    res = _verify_rebase_state(
        client,
        host=host,
        proj=proj,
        iid=iid,
        canonical=canonical,
        mr=mr,
        expected_source_branch=exp_src,
        expected_target_branch=exp_tgt,
        pre_source_sha=pre_src_sha if pre_src_sha and obs_sha != pre_src_sha else "",
        pre_target_tip_sha=pre_tgt_sha,
        reconciled=True,
        op_id=op_id,
    )
    if pre_src_sha and obs_sha == pre_src_sha:
        res["rebased"] = False
        res["already_up_to_date"] = True
        res["pre_source_sha"] = pre_src_sha
    return res, EXIT_OK
