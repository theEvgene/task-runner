"""Explicit MR merge pinned to a head SHA, with GitLab as policy authority.

The separate read-only readiness assessment is used by remediation. An
explicit merge does not require that diagnostic evidence: the only mutation
is GitLab's native merge endpoint carrying the expected SHA.
"""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .core_ci_wait import latest_pipeline_for_sha, pipeline_status_kind
from .core_gate import pipeline_verify
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_UNKNOWN_MUTATION,
    SHA_RE,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    validate_sha,
)
from .overview_readiness import parse_approvers, summarize_discussion_threads

MERGEABLE_STATES = {"mergeable", "can_be_merged"}
MERGE_ATTEMPT_PHASE = "put_attempted"


def _native_status(mr: dict[str, Any]) -> str:
    value = mr.get("detailed_merge_status")
    if not isinstance(value, str) or not value:
        value = mr.get("merge_status")
    return value if isinstance(value, str) else ""


def _result_sha(mr: dict[str, Any], squash: bool) -> str:
    squash_sha = str(mr.get("squash_commit_sha") or "").lower()
    merge_sha = str(mr.get("merge_commit_sha") or "").lower()
    if not squash and squash_sha:
        return ""
    if squash and SHA_RE.fullmatch(squash_sha):
        return squash_sha
    return merge_sha if SHA_RE.fullmatch(merge_sha) else ""


def _approval_assessment(
    client: GitLabClient, host: str, project: str, iid: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    blockers: list[dict[str, Any]] = []
    try:
        approvals = client.get(host, f"/projects/{project}/merge_requests/{iid}/approvals")
    except TGitlabError:
        approvals = None
    try:
        rules_raw = client.get(host, f"/projects/{project}/merge_requests/{iid}/approval_state")
    except TGitlabError:
        rules_raw = None
    names, approvers_valid = parse_approvers(approvals)
    rules = rules_raw.get("rules") if isinstance(rules_raw, dict) else None
    # Mirror core_gate: a negative required count is unreadable evidence, not an
    # easy pass. Treat the whole rule set as unavailable so no merge is sent.
    rules_valid = isinstance(rules, list) and all(
        isinstance(rule, dict)
        and isinstance(rule.get("name"), str)
        and type(rule.get("approvals_required")) is int
        and rule["approvals_required"] >= 0
        and type(rule.get("approved")) is bool
        for rule in rules
    )
    evidence = {
        "approvers": names if approvers_valid else None,
        "required_rules": (
            [{"name": rule["name"], "satisfied": rule["approved"]} for rule in rules if rule["approvals_required"] > 0]
            if rules_valid
            else None
        ),
    }
    if approvals is None or not approvers_valid:
        blockers.append({"code": "approval_evidence_incomplete", "detail": "approved_by unavailable"})
    if isinstance(approvals, dict) and "approvals_left" in approvals:
        remaining = approvals["approvals_left"]
        if type(remaining) is not int or remaining < 0:
            blockers.append({"code": "approval_evidence_incomplete", "detail": "approvals_left invalid"})
        elif remaining > 0:
            blockers.append({"code": "approvals_outstanding", "detail": remaining})
    if not rules_valid:
        blockers.append({"code": "required_approval_rules_unavailable", "detail": "approval_state rules invalid"})
    else:
        for rule in rules:
            if rule["approvals_required"] > 0 and not rule["approved"]:
                blockers.append(
                    {
                        "code": "approval_rule_unsatisfied",
                        "detail": rule["name"],
                        "required": rule["approvals_required"],
                    }
                )
    return evidence, blockers


def _discussion_assessment(
    client: GitLabClient, host: str, project: str, iid: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    paged = client.paginate(host, f"/projects/{project}/merge_requests/{iid}/discussions")
    # Fail closed on unreadable threads: dropping a null/non-object note would
    # otherwise look like a clean "no unresolved discussions" result.
    unreadable = any(
        not isinstance(disc, dict)
        or not isinstance(disc.get("notes"), list)
        or any(
            not isinstance(note, dict) or ("resolved" in note and "resolvable" not in note)
            for note in disc["notes"]
        )
        for disc in paged["items"]
    )
    if unreadable:
        evidence = {
            "summary": {
                "status": "unknown",
                "complete": False,
                "has_unresolved": None,
                "unresolved_count": None,
            },
            "complete": False,
            "reasons": ["unreadable_discussion_notes"],
        }
        return evidence, [
            {"code": "discussions_incomplete", "detail": "discussion notes unreadable"}
        ]
    summary, complete, reasons = summarize_discussion_threads(
        paged["items"], paged["completeness"]
    )
    evidence = {"summary": summary, "complete": complete, "reasons": reasons}
    blockers: list[dict[str, Any]] = []
    if not complete:
        blockers.append({"code": "discussions_incomplete", "detail": reasons})
    elif summary.get("has_unresolved") is True:
        blockers.append(
            {
                "code": "discussions_not_resolved",
                "detail": summary.get("unresolved_count"),
            }
        )
    return evidence, blockers


def _ci_assessment(
    client: GitLabClient,
    *,
    host: str,
    project: str,
    iid: int,
    canonical: str,
    expected: str,
    profile_file: str | None,
    profile_sha256: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if profile_file:
        try:
            gate, _ = pipeline_verify(
                client,
                mr_url=canonical,
                expected_sha=expected,
                profile_file=profile_file,
                profile_sha256=profile_sha256,
            )
        except TGitlabError as exc:
            return {"mode": "strict_profile", "gate": None, "error": exc.code}, [
                {"code": "required_ci_unavailable", "detail": exc.code}
            ]
        evidence = {"mode": "strict_profile", "gate": gate}
        verdict = gate.get("verdict")
        if verdict != "passed":
            return evidence, [
                {
                    "code": f"required_ci_{verdict or 'unavailable'}",
                    "detail": gate.get("reason"),
                    "failed_job": gate.get("failed_job"),
                }
            ]
        return evidence, []

    pipeline, completeness = latest_pipeline_for_sha(client, host, project, iid, expected)
    if not completeness.get("comprehensive", True):
        return {"mode": "pipeline", "pipeline": pipeline, "completeness": completeness}, [
            {"code": "ci_unknown", "detail": "pipeline list incomplete"}
        ]
    if pipeline is None:
        return {"mode": "pipeline", "pipeline": None}, [
            {"code": "ci_absent", "detail": "no pipeline for the reviewed SHA"}
        ]
    pipeline_id = int(pipeline["id"])
    detail = client.get(host, f"/projects/{project}/pipelines/{pipeline_id}")
    detail_ok = (
        isinstance(detail, dict)
        and type(detail.get("id")) is int
        and int(detail["id"]) == pipeline_id
        and isinstance(detail.get("sha"), str)
        and detail["sha"].lower() == expected
    )
    summary = {
        "id": pipeline_id,
        "sha": expected,
        "status": (detail or pipeline).get("status"),
        "web_url": (detail or pipeline).get("web_url"),
        "completeness": completeness,
    }
    if not detail_ok:
        return {"mode": "pipeline", "pipeline": summary}, [
            {"code": "ci_unknown", "detail": "pipeline identity or SHA unverified"}
        ]
    kind = pipeline_status_kind(summary.get("status"))
    if kind == "passed":
        return {"mode": "pipeline", "pipeline": summary}, []
    code = {"pending": "ci_pending", "failed": "ci_failed"}.get(kind, "ci_unknown")
    return {"mode": "pipeline", "pipeline": summary}, [
        {"code": code, "detail": summary.get("status")}
    ]


def assess_merge(
    client: GitLabClient,
    *,
    mr_url: str,
    expected_sha: str,
    profile_file: str | None = None,
    profile_sha256: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Read strict readiness evidence for the separate remediation intent."""
    ident = parse_mr_url(mr_url)
    host, project, iid, canonical = (
        ident["host"], ident["project_encoded"], ident["iid"], ident["url"],
    )
    expected = validate_sha(expected_sha)
    mr = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} metadata or head SHA unavailable", exit_code=EXIT_BLOCKED)
    observed = str(mr["sha"]).lower()
    blockers: list[dict[str, Any]] = []
    if observed != expected:
        blockers.append({"code": "head_drift", "detail": {"expected": expected, "observed": observed}})
    if mr.get("state") != "opened":
        blockers.append({"code": "not_open", "detail": mr.get("state")})
    if bool(mr.get("draft")):
        blockers.append({"code": "draft_status", "detail": True})
    native = _native_status(mr)
    if native not in MERGEABLE_STATES:
        blockers.append({"code": "native_merge_blocked", "detail": native or "merge_status_unavailable"})
    if bool(mr.get("has_conflicts")):
        blockers.append({"code": "conflict", "detail": True})

    approval_evidence, approval_blockers = _approval_assessment(client, host, project, iid)
    blockers.extend(approval_blockers)
    discussion_evidence, discussion_blockers = _discussion_assessment(client, host, project, iid)
    blockers.extend(discussion_blockers)
    ci_evidence, ci_blockers = _ci_assessment(
        client, host=host, project=project, iid=iid, canonical=canonical,
        expected=expected, profile_file=profile_file, profile_sha256=profile_sha256,
    )
    blockers.extend(ci_blockers)

    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    after_sha = str((after or {}).get("sha") or "").lower() if isinstance(after, dict) else ""
    if after_sha != observed:
        blockers.append({"code": "head_drift", "detail": {"expected": expected, "observed": after_sha}})
    elif isinstance(after, dict) and _native_status(after) != native:
        blockers.append({"code": "mergeability_changed", "detail": _native_status(after)})

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for blocker in blockers:
        code = str(blocker.get("code") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        deduped.append(blocker)
    evidence = {
        "head_sha": {"expected": expected, "observed": observed, "after_read": after_sha or None},
        "state": mr.get("state"),
        "draft": bool(mr.get("draft")),
        "native_mergeability": {"status": native, "mergeable": native in MERGEABLE_STATES},
        "approvals": approval_evidence,
        "discussions": discussion_evidence,
        "ci": ci_evidence,
    }
    return mr, deduped, evidence


def _blocked_payload(
    canonical: str, expected: str, mr: dict[str, Any], blockers: list[dict[str, Any]], evidence: dict[str, Any]
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = [
        {
            "kind": "overview",
            "command": f"t-gitlab overview --url {canonical}",
            "reason": "Inspect current approvals, CI, discussions, and mergeability",
            "args": {"url": canonical},
        }
    ]
    if any(b["code"] == "discussions_not_resolved" for b in blockers):
        candidates.append(
            {
                "kind": "discussions",
                "command": f"t-gitlab discussions --url {canonical} --unresolved",
                "reason": "Read unresolved blocking discussions",
                "args": {"url": canonical, "unresolved": True},
            }
        )
    if any(str(b["code"]).startswith("ci_") or str(b["code"]).startswith("required_ci_") for b in blockers):
        candidates.append(
            {
                "kind": "ci_wait",
                "command": f"t-gitlab ci-wait --url {canonical} --expected-sha {expected}",
                "reason": "Wait bounded for the exact SHA pipeline to reach a terminal verdict",
                "args": {"url": canonical, "expected_sha": expected},
            }
        )
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "command": "merge-mr",
        "mr_url": canonical,
        "expected_sha": expected,
        "observed_sha": str((mr or {}).get("sha") or "").lower() or None,
        "verdict": "blocked",
        "blockers": blockers,
        "evidence": evidence,
        "next_actions": build_next_actions(candidates),
    }


def prewrite_snapshot_merge(client: GitLabClient, *, mr_url: str) -> dict[str, Any]:
    ident = parse_mr_url(mr_url)
    mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
    if not isinstance(mr, dict):
        return {"pre_state": None, "pre_sha": None}
    return {
        "pre_state": mr.get("state"),
        "pre_sha": str(mr.get("sha") or "").lower() or None,
        "pre_native_status": _native_status(mr),
        "pre_merge_commit_sha": mr.get("merge_commit_sha"),
        "pre_squash_commit_sha": mr.get("squash_commit_sha"),
    }


def merge_mr(
    client: GitLabClient,
    *,
    mr_url: str,
    expected_sha: str,
    squash: bool = True,
    remove_source_branch: bool = False,
    profile_file: str | None = None,
    profile_sha256: str | None = None,
    plan_only: bool = False,
    on_attempt: Any | None = None,
) -> tuple[dict[str, Any], int]:
    """Submit the requested SHA to GitLab and verify the result; no implicit policy gate."""
    ident = parse_mr_url(mr_url)
    host, project, iid, canonical = (
        ident["host"], ident["project_encoded"], ident["iid"], ident["url"],
    )
    expected = validate_sha(expected_sha)
    endpoint = f"PUT /projects/{project}/merge_requests/{iid}/merge"
    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "merge-mr",
            "mr_url": canonical,
            "expected_sha": expected,
            "endpoint": endpoint,
            "controls": {
                "squash": bool(squash),
                "remove_source_branch": bool(remove_source_branch),
            },
            "guards": ["exact expected head SHA"] + (
                ["explicitly requested CI profile"] if profile_file else []
            ),
            "policy_authority": "gitlab",
            "next_actions": [],
        }, 0

    # Read identity, not readiness. Approval, discussion and pipeline evidence
    # may be unavailable to this account even when the native merge is allowed.
    # Do not duplicate GitLab's policy or veto a caller-authorized merge.
    mr = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{iid} metadata or head SHA unavailable", exit_code=EXIT_BLOCKED)
    observed = str(mr["sha"]).lower()
    native = _native_status(mr)
    evidence = {
        "policy_authority": "gitlab",
        "head_sha": {"expected": expected, "observed": observed, "after_read": observed},
        "state": mr.get("state"),
        "draft": bool(mr.get("draft")),
        "native_mergeability": {"status": native, "mergeable": native in MERGEABLE_STATES},
        "approvals": None,
        "discussions": None,
        "ci": None,
    }
    if observed != expected:
        blockers = [{"code": "head_drift", "detail": {"expected": expected, "observed": observed}}]
        return _blocked_payload(canonical, expected, mr, blockers, evidence), EXIT_BLOCKED

    # An explicitly supplied profile is a separate caller-selected CI contract,
    # never an implicit requirement of merge-mr.
    if profile_file:
        ci, blockers = _ci_assessment(
            client, host=host, project=project, iid=iid, canonical=canonical,
            expected=expected, profile_file=profile_file, profile_sha256=profile_sha256,
        )
        evidence["ci"] = ci
        if blockers:
            return _blocked_payload(canonical, expected, mr, blockers, evidence), EXIT_BLOCKED

    body = {
        "sha": expected,
        "squash": bool(squash),
        "should_remove_source_branch": bool(remove_source_branch),
    }
    # Durably mark the mutation as attempted before the single PUT so any later
    # acknowledgement failure can only be recovered by same-op readback.
    if on_attempt is not None:
        on_attempt({"mutation_phase": MERGE_ATTEMPT_PHASE, "attempted_sha": expected})
    try:
        acknowledgement = client.put(host, f"/projects/{project}/merge_requests/{iid}/merge", body)
    except TGitlabError as put_exc:
        http_status = put_exc.details.get("http_status")
        if http_status in (400, 401, 403, 404, 405, 409, 422):
            if on_attempt is not None:
                on_attempt({"put_rejected_http_status": http_status})
            raise TGitlabError(
                "merge_mr_rejected",
                f"GitLab rejected the merge request for MR !{iid} with HTTP {http_status}",
                exit_code=EXIT_UNKNOWN_MUTATION,
                hint="Use the original operation ID for readback",
                details={"mr_url": canonical, "expected_sha": expected, "http_status": http_status},
            ) from put_exc
        raise TGitlabError(
            "merge_mr_unconfirmed",
            f"Merge request for MR !{iid} may have been sent but was not acknowledged",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint="Run `t-gitlab resume --op-id <OP_ID>` to verify the merge without repeating it",
            details={"mr_url": canonical, "expected_sha": expected, "mutation_phase": MERGE_ATTEMPT_PHASE, "put_error": put_exc.code},
        ) from put_exc
    acknowledged_sha = ""
    if (isinstance(acknowledgement, dict) and acknowledgement.get("state") == "merged"
        and str(acknowledgement.get("sha") or "").lower() == expected):
        acknowledged_sha = _result_sha(acknowledgement, squash)
        if acknowledged_sha and on_attempt is not None:
            on_attempt({"acknowledged_result_sha": acknowledged_sha})
    try:
        readback = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    except TGitlabError as read_exc:
        raise TGitlabError(
            "merge_mr_unconfirmed",
            f"MR !{iid} readback failed after the merge request was sent",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint="Run `t-gitlab resume --op-id <OP_ID>` to verify the merge without repeating it",
            details={"mr_url": canonical, "expected_sha": expected, "mutation_phase": MERGE_ATTEMPT_PHASE, "readback_error": read_exc.code},
        ) from read_exc
    if not isinstance(readback, dict) or readback.get("state") != "merged":
        raise TGitlabError(
            "merge_mr_unconfirmed",
            f"MR !{iid} did not read back as merged after the merge request",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint="Run `t-gitlab resume --op-id <OP_ID>` to verify the merge without repeating it",
            details={
                "mr_url": canonical,
                "expected_sha": expected,
                "observed_sha": (readback or {}).get("sha") if isinstance(readback, dict) else None,
                "state": (readback or {}).get("state") if isinstance(readback, dict) else None,
                "mutation_phase": MERGE_ATTEMPT_PHASE,
            },
        )
    observed_head = str(readback.get("sha") or "").lower()
    if observed_head != expected:
        raise TGitlabError(
            "merge_mr_head_unconfirmed",
            f"MR !{iid} is merged but its head {observed_head or 'unavailable'} does not match the requested SHA",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint="Run `t-gitlab resume --op-id <OP_ID>` to reconcile the merged state read-only",
            details={"mr_url": canonical, "expected_sha": expected, "observed_sha": observed_head or None},
        )
    result_sha = _result_sha(readback, bool(squash))
    if not result_sha or result_sha != acknowledged_sha:
        raise TGitlabError(
            "merge_mr_result_sha_unconfirmed",
            f"MR !{iid} is merged but its resulting SHA cannot be tied to the merge acknowledgement",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint="Run `t-gitlab resume --op-id <OP_ID>` to reconcile the merged state",
            details={"mr_url": canonical, "expected_sha": expected},
        )
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "merge-mr",
        "mr_url": canonical,
        "expected_sha": expected,
        "previous_head_sha": evidence["head_sha"]["observed"],
        "state": readback.get("state"),
        "merged_at": readback.get("merged_at"),
        "merge_commit_sha": readback.get("merge_commit_sha"),
        "squash_commit_sha": readback.get("squash_commit_sha"),
        "resulting_sha": result_sha,
        "controls": body,
        "evidence": evidence,
        "next_actions": build_next_actions(
            [
                {
                    "kind": "overview",
                    "command": f"t-gitlab overview --url {canonical}",
                    "reason": "Read the merged MR state",
                    "args": {"url": canonical},
                }
            ]
        ),
    }, 0
