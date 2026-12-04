"""Same-operation read-only reconciliation for guarded merge-mr."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .core_merge import _result_sha
from .gitlab_client import GitLabClient
from .models import EXIT_OK, EXIT_UNKNOWN_MUTATION, parse_mr_url


def _unknown(op_id: Any, cmd: str, target: str, code: str, message: str):
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "op_id": op_id,
        "command": cmd,
        "target": target,
        "error": {"code": code, "message": message, "details": {}},
        "next_actions": [],
    }, EXIT_UNKNOWN_MUTATION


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


def reconcile_merge(client: GitLabClient, op_record: dict[str, Any]) -> tuple[dict[str, Any], int]:
    params = op_record.get("params") or {}
    pre_write = op_record.get("pre_write") or {}
    op_id = op_record.get("op_id")
    cmd = "merge-mr"
    ident = parse_mr_url(str(params.get("url") or ""))
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    expected = str(params.get("expected_sha") or "").lower()
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr, dict):
        return _unknown(op_id, cmd, canonical, "merge_reconcile_mr_unavailable", "MR readback unavailable")
    state = str(mr.get("state") or "")
    if state == "merged":
        if pre_write.get("pre_state") != "opened":
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_pre_state_unavailable",
                "Pre-merge state was not durably recorded; cannot attribute the merged state",
            )
        pre_sha = str(pre_write.get("pre_sha") or "").lower()
        if expected and pre_sha and pre_sha != expected:
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_sha_mismatch",
                "Pre-merge head SHA differs from the requested expected SHA",
            )
        result_sha = _result_sha(mr, bool(params.get("squash", True)))
        if not result_sha:
            return _unknown(
                op_id, cmd, canonical, "merge_reconcile_result_sha_unavailable",
                "MR is merged but no resulting SHA is readable",
            )
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "verified": True,
            "reconciled": True,
            "op_id": op_id,
            "command": "merge-mr",
            "mr_url": canonical,
            "expected_sha": expected or None,
            "state": state,
            "merge_commit_sha": mr.get("merge_commit_sha"),
            "squash_commit_sha": mr.get("squash_commit_sha"),
            "resulting_sha": result_sha,
            "next_actions": [],
        }, EXIT_OK
    if state in ("opened", "closed", "locked"):
        return _not_observed(op_id, cmd, canonical)
    return _unknown(op_id, cmd, canonical, "merge_reconcile_state_unknown", f"MR state {state!r} is not reconcilable")
