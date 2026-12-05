"""Same-operation read-only reconciliation for guarded merge-mr."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .core_merge import MERGE_ATTEMPT_PHASE, _result_sha
from .gitlab_client import GitLabClient
from .models import EXIT_OK, EXIT_UNKNOWN_MUTATION, build_next_actions, parse_mr_url


def _unknown(
    op_id: Any,
    cmd: str,
    target: str,
    code: str,
    message: str,
    *,
    hint: str | None = None,
    next_actions: list[dict[str, Any]] | None = None,
):
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "op_id": op_id,
        "command": cmd,
        "target": target,
        "error": {"code": code, "message": message, "details": {}},
        "next_actions": build_next_actions(next_actions or []),
    }
    if hint:
        payload["error"]["hint"] = hint
    return payload, EXIT_UNKNOWN_MUTATION


def _not_observed(op_id: Any, cmd: str, target: str):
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


def _pending(op_id: Any, cmd: str, target: str):
    """A merge request was sent but GitLab still reads unmerged: read-only retry only."""
    resume = f"t-gitlab resume --op-id {op_id}"
    return _unknown(
        op_id,
        cmd,
        target,
        "merge_reconcile_outcome_pending",
        "The merge request was already sent for this operation; its outcome is not yet visible",
        hint=f"Re-run `{resume}`; do not send the merge again",
        next_actions=[
            {
                "kind": "resume",
                "command": resume,
                "reason": "Repeat same-op readback only; never resend the merge",
                "args": {"op_id": op_id},
            }
        ],
    )


def reconcile_merge(client: GitLabClient, op_record: dict[str, Any]) -> tuple[dict[str, Any], int]:
    params = op_record.get("params") or {}
    pre_write = op_record.get("pre_write") or {}
    op_id = op_record.get("op_id")
    cmd = "merge-mr"
    ident = parse_mr_url(str(params.get("url") or ""))
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    expected = str(params.get("expected_sha") or "").lower()
    # Only an operation that durably recorded its PUT may attribute a merged state.
    attempted = pre_write.get("mutation_phase") == MERGE_ATTEMPT_PHASE
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr, dict):
        return _unknown(op_id, cmd, canonical, "merge_reconcile_mr_unavailable", "MR readback unavailable")
    state = str(mr.get("state") or "")
    if pre_write.get("put_rejected_http_status") is not None:
        payload, code = _unknown(
            op_id, cmd, canonical, "merge_reconcile_put_rejected",
            "GitLab rejected this operation's PUT; the observed MR state is independent of it",
        )
        payload["error"]["details"] = {
            "observed_state": state,
            "http_status": pre_write["put_rejected_http_status"],
        }
        return payload, code
    if state == "merged":
        if pre_write.get("pre_state") != "opened":
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_pre_state_unavailable",
                "Pre-merge state was not durably recorded; cannot attribute the merged state",
            )
        if not attempted:
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_attempt_unobserved",
                "No durable record that this operation sent the merge request; the merged state cannot be attributed",
            )
        pre_sha = str(pre_write.get("pre_sha") or "").lower()
        if not expected or not pre_sha or pre_sha != expected:
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_sha_mismatch",
                "Pre-merge head SHA differs from the requested expected SHA",
            )
        observed_head = str(mr.get("sha") or "").lower()
        if observed_head != expected:
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_source_sha_mismatch",
                f"Merged MR head {observed_head or 'unavailable'} does not match the requested expected SHA",
            )
        result_sha = _result_sha(mr, bool(params.get("squash", True)))
        if not result_sha or result_sha != pre_write.get("acknowledged_result_sha"):
            payload, code = _unknown(
                op_id, cmd, canonical, "merge_reconcile_attribution_unconfirmed",
                "MR is merged but the resulting SHA cannot be tied to this operation's acknowledgement",
            )
            payload["error"]["details"] = {"observed_state": state, "observed_head_sha": observed_head}
            return payload, code
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "verified": True,
            "reconciled": True,
            "op_id": op_id,
            "command": "merge-mr",
            "mr_url": canonical,
            "expected_sha": expected or None,
            "previous_head_sha": pre_sha or None,
            "state": state,
            "merge_commit_sha": mr.get("merge_commit_sha"),
            "squash_commit_sha": mr.get("squash_commit_sha"),
            "resulting_sha": result_sha,
            "next_actions": [],
        }, EXIT_OK
    if state in ("opened", "closed", "locked"):
        if attempted:
            return _pending(op_id, cmd, canonical)
        return _not_observed(op_id, cmd, canonical)
    return _unknown(op_id, cmd, canonical, "merge_reconcile_state_unknown", f"MR state {state!r} is not reconcilable")
