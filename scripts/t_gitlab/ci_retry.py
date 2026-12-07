"""Strict MR/SHA/pipeline-proven CI job retry and conservative readback reconciliation."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .gitlab_client import GitLabClient, encode_project
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    validate_host,
    validate_job_id,
    validate_project_path,
)


def _resolve_scope(
    *,
    mr_url: str | None = None,
    host: str | None = None,
    project: str | None = None,
) -> tuple[str, str, str | None, int | None, str]:
    if mr_url:
        ident = parse_mr_url(mr_url)
        return ident["host"], ident["project_encoded"], ident["url"], int(ident["iid"]), ident["url"]
    if not host or not project:
        raise TGitlabError("missing_project_scope", "Pass --url or both --host and --project for job-retry", exit_code=EXIT_INVALID)
    clean_host = validate_host(host)
    clean_proj = validate_project_path(project)
    return clean_host, encode_project(clean_proj), None, None, f"https://{clean_host}/{clean_proj}"


def _verify_mr_pipeline_provenance(
    client: GitLabClient,
    *,
    resolved_host: str,
    proj_enc: str,
    mr_iid: int,
    canonical_mr: str,
    old_jid: int,
    old_job_sha: str,
    pipeline_id: int,
) -> tuple[str, dict[str, Any]]:
    ov_action = [{"kind": "overview", "command": f"t-gitlab overview --url {canonical_mr}", "reason": "Inspect current MR head SHA and pipeline", "args": {"url": canonical_mr}}]
    mr = client.get(resolved_host, f"/projects/{proj_enc}/merge_requests/{mr_iid}")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"MR !{mr_iid} unavailable", exit_code=EXIT_BLOCKED, next_actions=ov_action)
    mr_sha = str(mr["sha"]).lower()

    if not old_job_sha:
        raise TGitlabError(
            "job_sha_unverifiable",
            f"Job {old_jid} has no commit SHA to verify against MR !{mr_iid} ({mr_sha})",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": mr_sha, "observed_sha": None, "job_id": old_jid},
            next_actions=ov_action,
        )
    if old_job_sha != mr_sha:
        raise TGitlabError(
            "job_sha_mismatch",
            f"Job {old_jid} belongs to SHA {old_job_sha}, expected current MR !{mr_iid} SHA {mr_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": mr_sha, "observed_sha": old_job_sha, "job_id": old_jid},
            next_actions=ov_action,
        )

    pipes_paged = client.paginate(resolved_host, f"/projects/{proj_enc}/merge_requests/{mr_iid}/pipelines")
    if not pipes_paged["completeness"]["comprehensive"]:
        raise TGitlabError(
            "incomplete_pipeline_provenance",
            "Cannot verify MR pipeline ownership: incomplete pagination",
            exit_code=EXIT_INCOMPLETE,
            details=pipes_paged["completeness"],
        )

    sha_pipes = [p for p in pipes_paged["items"] if str(p.get("sha") or "").lower() == mr_sha and type(p.get("id")) is int]
    if not sha_pipes:
        raise TGitlabError(
            "mr_pipeline_not_found",
            f"MR !{mr_iid} has no pipeline at current SHA {mr_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": mr_sha, "mr_iid": mr_iid},
            next_actions=ov_action,
        )
    current_mr_pid = max(int(p["id"]) for p in sha_pipes)
    if pipeline_id != current_mr_pid:
        on_this_mr = any(p.get("id") == pipeline_id for p in pipes_paged["items"])
        code = "job_pipeline_superseded" if on_this_mr else "job_mr_mismatch"
        msg = (
            f"Job {old_jid} belongs to superseded pipeline {pipeline_id}, current MR !{mr_iid} pipeline is {current_mr_pid}"
            if on_this_mr
            else f"Job {old_jid} (pipeline {pipeline_id}) does not belong to requested MR !{mr_iid} current pipeline {current_mr_pid}"
        )
        raise TGitlabError(
            code,
            msg,
            exit_code=EXIT_BLOCKED,
            details={
                "job_id": old_jid,
                "job_pipeline_id": pipeline_id,
                "current_mr_pipeline_id": current_mr_pid,
                "mr_iid": mr_iid,
                "expected_sha": mr_sha,
            },
            next_actions=ov_action,
        )

    pdetail = client.get(resolved_host, f"/projects/{proj_enc}/pipelines/{pipeline_id}")
    if not isinstance(pdetail, dict) or pdetail.get("id") != pipeline_id or str(pdetail.get("sha") or "").lower() != mr_sha:
        raise TGitlabError(
            "pipeline_sha_mismatch",
            f"Pipeline {pipeline_id} could not be pinned to MR !{mr_iid} SHA {mr_sha}",
            exit_code=EXIT_BLOCKED,
            details={"pipeline_id": pipeline_id, "expected_sha": mr_sha, "observed_sha": (pdetail or {}).get("sha") if isinstance(pdetail, dict) else None},
            next_actions=ov_action,
        )
    return mr_sha, {"mr_url": canonical_mr, "iid": mr_iid, "sha": mr_sha, "pipeline_id": current_mr_pid}


def prewrite_snapshot_job_retry(
    client: GitLabClient,
    *,
    job_id: int,
    mr_url: str | None = None,
    host: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Capture complete existing pipeline job IDs and expected SHA before POST retry."""
    old_jid = validate_job_id(job_id)
    resolved_host, proj_enc, _canonical_mr, mr_iid, _target = _resolve_scope(mr_url=mr_url, host=host, project=project)
    snap: dict[str, Any] = {"old_job_id": old_jid, "scope": "mr" if mr_url else "project", "baseline_complete": False}
    try:
        old_job = client.get(resolved_host, f"/projects/{proj_enc}/jobs/{old_jid}")
        if not isinstance(old_job, dict) or old_job.get("id") != old_jid or not old_job.get("name"):
            return snap
        snap["job_name"] = str(old_job["name"])
        pid = (old_job.get("pipeline") or {}).get("id") if isinstance(old_job.get("pipeline"), dict) else None
        if isinstance(pid, bool) or type(pid) is not int or pid < 1:
            return snap
        snap["pipeline_id"] = pid
        if mr_iid is not None:
            mr = client.get(resolved_host, f"/projects/{proj_enc}/merge_requests/{mr_iid}")
            if not isinstance(mr, dict) or not mr.get("sha"):
                return snap
            snap["expected_sha"] = str(mr["sha"]).lower()
        else:
            csha = str(((old_job.get("commit") or {}).get("id")) or "").lower()
            if csha:
                snap["expected_sha"] = csha
        jobs_paged = client.paginate(resolved_host, f"/projects/{proj_enc}/pipelines/{pid}/jobs?include_retried=true")
        if jobs_paged["completeness"]["comprehensive"] and any(j.get("id") == old_jid for j in jobs_paged["items"]):
            snap["existing_job_ids"] = [int(j["id"]) for j in jobs_paged["items"] if type(j.get("id")) is int]
            snap["baseline_complete"] = True
    except TGitlabError:
        snap["baseline_complete"] = False
    return snap


def _verify_new_attempt(
    client: GitLabClient,
    *,
    resolved_host: str,
    proj_enc: str,
    new_jid: int,
    job_name: str,
    pipeline_id: int,
    expected_sha: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    verified_job = client.get(resolved_host, f"/projects/{proj_enc}/jobs/{new_jid}")
    if not isinstance(verified_job, dict) or verified_job.get("id") != new_jid:
        raise TGitlabError("retry_readback_missing", f"New job attempt {new_jid} not found on readback", exit_code=EXIT_UNKNOWN_MUTATION)

    rb_name = str(verified_job.get("name") or "")
    if rb_name != job_name:
        raise TGitlabError("retry_identity_mismatch", f"Retried job {new_jid} name {rb_name!r} != expected {job_name!r}", exit_code=EXIT_UNKNOWN_MUTATION)

    rb_pipe = (verified_job.get("pipeline") or {}).get("id") if isinstance(verified_job.get("pipeline"), dict) else None
    if rb_pipe != pipeline_id:
        raise TGitlabError("retry_pipeline_mismatch", f"Retried job {new_jid} pipeline {rb_pipe!r} != {pipeline_id!r}", exit_code=EXIT_UNKNOWN_MUTATION)

    rb_sha = str(((verified_job.get("commit") or {}).get("id")) or "").lower()
    if expected_sha and rb_sha != expected_sha:
        raise TGitlabError(
            "retry_sha_mismatch",
            f"Retried job {new_jid} commit {rb_sha or None} != expected {expected_sha}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"expected_sha": expected_sha, "observed_sha": rb_sha or None, "new_job_id": new_jid},
        )

    jobs_paged = client.paginate(resolved_host, f"/projects/{proj_enc}/pipelines/{pipeline_id}/jobs?include_retried=true")
    if not jobs_paged["completeness"]["comprehensive"] or not any(j.get("id") == new_jid for j in jobs_paged["items"]):
        raise TGitlabError(
            "retry_pipeline_readback_missing",
            f"New job {new_jid} could not be confirmed inside complete pipeline {pipeline_id} job list",
            exit_code=EXIT_UNKNOWN_MUTATION,
        )

    verification = {
        "identity_verified": True,
        "pipeline_verified": True,
        "sha_verified": bool(expected_sha and rb_sha == expected_sha),
        "new_job_id": new_jid,
        "job_name": rb_name,
        "pipeline_id": pipeline_id,
        "sha": rb_sha or None,
    }
    return verified_job, verification


def _retry_response(
    *,
    resolved_host: str,
    project: str | None,
    canonical_mr: str | None,
    mr_provenance: dict[str, Any] | None,
    old_jid: int,
    new_jid: int,
    verified_job: dict[str, Any],
    verification: dict[str, Any],
    reconciled: bool = False,
    op_id: str | None = None,
) -> dict[str, Any]:
    target_arg = f"--url {canonical_mr}" if canonical_mr else f"--host {resolved_host} --project {project}"
    next_candidates = [
        {
            "kind": "job_log",
            "command": f"t-gitlab job-log {target_arg} --job-id {new_jid}",
            "reason": "Inspect trace of the verified retried job attempt",
            "args": {"job_id": new_jid, **({"url": canonical_mr} if canonical_mr else {"host": resolved_host, "project": project})},
        }
    ]
    if canonical_mr:
        next_candidates.append({"kind": "overview", "command": f"t-gitlab overview --url {canonical_mr}", "reason": "Check updated MR pipeline", "args": {"url": canonical_mr}})
    outcome = verified_job.get("status")
    out: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "verified": True,
        "command": "job-retry",
        "scope": "mr" if canonical_mr else "project",
        "mr_provenance": mr_provenance,
        "old_job_id": old_jid,
        "new_job_id": new_jid,
        "job_name": verification["job_name"],
        "pipeline_id": verification["pipeline_id"],
        "attempt_verification": verification,
        "outcome": outcome,
        "status": outcome,
        "web_url": verified_job.get("web_url"),
        "next_actions": build_next_actions(next_candidates),
    }
    if reconciled:
        out["reconciled"] = True
        out["op_id"] = op_id
    return out


def retry_job(
    client: GitLabClient,
    *,
    job_id: int,
    mr_url: str | None = None,
    host: str | None = None,
    project: str | None = None,
    plan_only: bool = False,
    on_submitted: Any | None = None,
    on_before_post: Any | None = None,
    expected_head: str | None = None,
    expected_pipeline_id: int | None = None,
    require_approval: bool = False,
) -> tuple[dict[str, Any], int]:
    """Retry failed CI job after proving MR/SHA/pipeline/attempt currency, then verify new attempt."""
    old_jid = validate_job_id(job_id)
    resolved_host, proj_enc, canonical_mr, mr_iid, _target = _resolve_scope(mr_url=mr_url, host=host, project=project)
    if plan_only:
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "job-retry", "scope": "mr" if canonical_mr else "project", "mr_provenance": {"mr_url": canonical_mr} if canonical_mr else None, "old_job_id": old_jid, "endpoint": f"POST /projects/{proj_enc}/jobs/{old_jid}/retry", "next_actions": []}, EXIT_OK

    old_job = client.get(resolved_host, f"/projects/{proj_enc}/jobs/{old_jid}")
    if not isinstance(old_job, dict) or old_job.get("id") != old_jid:
        raise TGitlabError("job_not_found", f"Job {old_jid} not found", exit_code=EXIT_BLOCKED)
    job_name = str(old_job.get("name") or "")
    if not job_name:
        raise TGitlabError("job_not_found", f"Job {old_jid} missing job name", exit_code=EXIT_BLOCKED)
    old_status = str(old_job.get("status") or "").lower()
    if old_status != "failed":
        raise TGitlabError("job_not_failed", f"Job {old_jid} has status {old_status!r}; refusing to retry", exit_code=EXIT_BLOCKED, details={"job_id": old_jid, "status": old_status})
    if old_job.get("retried") is True:
        raise TGitlabError("job_already_retried", f"Job {old_jid} is already retried", exit_code=EXIT_BLOCKED, details={"job_id": old_jid, "retried": True})
    pipeline_id = (old_job.get("pipeline") or {}).get("id") if isinstance(old_job.get("pipeline"), dict) else None
    if isinstance(pipeline_id, bool) or type(pipeline_id) is not int or pipeline_id < 1:
        raise TGitlabError("job_pipeline_unverifiable", f"Job {old_jid} has no valid pipeline ID", exit_code=EXIT_BLOCKED)

    old_job_sha = str(((old_job.get("commit") or {}).get("id")) or "").lower()
    mr_provenance: dict[str, Any] | None = None
    expected_sha: str | None = old_job_sha or None
    if mr_iid is not None and canonical_mr is not None:
        expected_sha, mr_provenance = _verify_mr_pipeline_provenance(client, resolved_host=resolved_host, proj_enc=proj_enc, mr_iid=mr_iid, canonical_mr=canonical_mr, old_jid=old_jid, old_job_sha=old_job_sha, pipeline_id=pipeline_id)

    pre_jobs = client.paginate(resolved_host, f"/projects/{proj_enc}/pipelines/{pipeline_id}/jobs?include_retried=true")
    if not pre_jobs["completeness"]["comprehensive"]:
        raise TGitlabError("incomplete_pipeline_jobs", f"Cannot verify job {old_jid} latest attempt: incomplete pagination", exit_code=EXIT_INCOMPLETE, details=pre_jobs["completeness"])
    same_name = [j for j in pre_jobs["items"] if str(j.get("name") or "") == job_name and type(j.get("id")) is int]
    if not any(j["id"] == old_jid for j in same_name):
        raise TGitlabError("job_not_in_pipeline", f"Job {old_jid} not in pipeline {pipeline_id}", exit_code=EXIT_BLOCKED)
    newer = sorted(j["id"] for j in same_name if j["id"] > old_jid)
    if newer:
        raise TGitlabError("job_stale_attempt", f"Job {old_jid} ({job_name}) superseded by {newer}", exit_code=EXIT_BLOCKED, details={"job_id": old_jid, "newer_job_ids": newer, "pipeline_id": pipeline_id})

    if require_approval:
        from .remediation_guard import guard_retry
        guard_retry(client, canonical_mr, expected_head, old_job, expected_pipeline_id)
        # Recheck provenance before POST.
        _verify_mr_pipeline_provenance(client, resolved_host=resolved_host, proj_enc=proj_enc,
            mr_iid=mr_iid, canonical_mr=canonical_mr, old_jid=old_jid,
            old_job_sha=old_job_sha, pipeline_id=pipeline_id)
    if on_before_post is not None:
        on_before_post({
            "old_job_id": old_jid, "scope": "mr" if canonical_mr else "project", "job_name": job_name,
            "pipeline_id": pipeline_id, "expected_sha": expected_sha,
            "existing_job_ids": sorted(j["id"] for j in pre_jobs["items"] if type(j.get("id")) is int),
            "baseline_complete": True, "eligible_for_post": True, "post_attempted": True,
        })

    from .remediation_guard import submit_retry
    retried = submit_retry(client, resolved_host, f"/projects/{proj_enc}/jobs/{old_jid}/retry", require_approval)
    new_jid = retried.get("id") if isinstance(retried, dict) else None
    if isinstance(new_jid, bool) or type(new_jid) is not int or new_jid <= old_jid:
        raise TGitlabError("retry_unconfirmed", f"Retry of job {old_jid} returned invalid ID ({new_jid!r})", exit_code=EXIT_UNKNOWN_MUTATION)
    if on_submitted is not None:
        on_submitted(new_jid)

    verified_job, verification = _verify_new_attempt(client, resolved_host=resolved_host, proj_enc=proj_enc, new_jid=new_jid, job_name=job_name, pipeline_id=pipeline_id, expected_sha=expected_sha)
    return _retry_response(resolved_host=resolved_host, project=project, canonical_mr=canonical_mr, mr_provenance=mr_provenance, old_jid=old_jid, new_jid=new_jid, verified_job=verified_job, verification=verification), EXIT_OK


def reconcile_job_retry(client: GitLabClient, op_record: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Conservatively reconcile interrupted job-retry using verified new_job_id without guessing."""
    params = op_record.get("params") or {}
    pre_write = op_record.get("pre_write") or {}
    op_id = op_record.get("op_id")
    old_jid = int(params.get("job_id") or 0)
    resolved_host, proj_enc, canonical_mr, mr_iid, target = _resolve_scope(mr_url=params.get("url"), host=params.get("host"), project=params.get("project"))

    if op_record.get("status") == "blocked" or pre_write.get("eligible_for_post") is False or pre_write.get("post_attempted") is False:
        code_err = op_record.get("error_code") or "job_retry_pre_post_refused"
        return {"schema": SCHEMA_VERSION, "ok": False, "reconciled": True, "applied": False, "op_id": op_id, "command": "job-retry", "target": target, "error": {"code": code_err, "message": f"Job retry {old_jid} was blocked before POST; no retry attempted"}, "next_actions": []}, int(op_record.get("exit_code") or EXIT_BLOCKED)

    old_job = client.get(resolved_host, f"/projects/{proj_enc}/jobs/{old_jid}")
    if not isinstance(old_job, dict) or old_job.get("id") != old_jid:
        return _unknown_retry(op_id, target, "retry_reconcile_unproven", f"Original job {old_jid} unavailable")
    jname = str(old_job.get("name") or "")
    pid = (old_job.get("pipeline") or {}).get("id") if isinstance(old_job.get("pipeline"), dict) else None
    old_sha = str(((old_job.get("commit") or {}).get("id")) or "").lower()
    if not jname or type(pid) is not int or pid < 1:
        return _unknown_retry(op_id, target, "retry_reconcile_unproven", f"Original job {old_jid} lacks name or pipeline")

    expected_sha = str(pre_write.get("expected_sha") or old_sha or "").lower() or None
    mr_provenance: dict[str, Any] | None = None
    if mr_iid is not None and canonical_mr is not None:
        try:
            mr_sha, mr_provenance = _verify_mr_pipeline_provenance(client, resolved_host=resolved_host, proj_enc=proj_enc, mr_iid=mr_iid, canonical_mr=canonical_mr, old_jid=old_jid, old_job_sha=old_sha, pipeline_id=pid)
            if pre_write.get("expected_sha") and mr_sha != str(pre_write["expected_sha"]).lower():
                return _unknown_retry(op_id, target, "retry_reconcile_sha_drifted", f"MR !{mr_iid} SHA moved during reconciliation")
            expected_sha = mr_sha
        except TGitlabError as exc:
            return _unknown_retry(op_id, target, "retry_reconcile_unproven", exc.message, details=exc.details)

    exact_new = pre_write.get("new_job_id")
    if type(exact_new) is int and exact_new > old_jid:
        try:
            verified_job, verification = _verify_new_attempt(client, resolved_host=resolved_host, proj_enc=proj_enc, new_jid=exact_new, job_name=jname, pipeline_id=pid, expected_sha=expected_sha)
        except TGitlabError as exc:
            return _unknown_retry(op_id, target, exc.code, exc.message, details=exc.details)
        return _retry_response(resolved_host=resolved_host, project=params.get("project"), canonical_mr=canonical_mr, mr_provenance=mr_provenance, old_jid=old_jid, new_jid=exact_new, verified_job=verified_job, verification=verification, reconciled=True, op_id=op_id), EXIT_OK

    if "existing_job_ids" not in pre_write or not isinstance(pre_write.get("existing_job_ids"), list) or pre_write.get("baseline_complete") is False:
        return _unknown_retry(op_id, target, "retry_reconcile_baseline_incomplete", "Pre-write pipeline job baseline missing or incomplete; cannot prove retry attempt ownership")

    jobs_paged = client.paginate(resolved_host, f"/projects/{proj_enc}/pipelines/{pid}/jobs?include_retried=true")
    if not jobs_paged["completeness"]["comprehensive"]:
        return _unknown_retry(op_id, target, "retry_reconcile_incomplete", "Pipeline job pagination incomplete", details=jobs_paged["completeness"])

    pre_ids = set(pre_write["existing_job_ids"])
    newer = [j for j in jobs_paged["items"] if str(j.get("name") or "") == jname and type(j.get("id")) is int and j["id"] > old_jid and j["id"] not in pre_ids]
    if not newer:
        return _unknown_retry(op_id, target, "retry_reconcile_not_observed", "No new retry attempt is visible; an interrupted POST may still complete")
    if len(newer) > 1:
        return _unknown_retry(op_id, target, "retry_reconcile_ambiguous", f"Multiple newer attempts {[j['id'] for j in newer]} exist for {jname!r}", details={"candidate_job_ids": [j["id"] for j in newer], "pipeline_id": pid})

    cand_id = int(newer[0]["id"])
    return _unknown_retry(op_id, target, "retry_reconcile_identity_unproven", f"Newer attempt {cand_id} for {jname!r} observed without verified POST new_job_id; cannot attribute retry ownership", details={"candidate_job_id": cand_id, "pipeline_id": pid})


def _unknown_retry(op_id: Any, target: str, code: str, message: str, *, details: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "reconciled": True,
        "applied": None,
        "op_id": op_id,
        "command": "job-retry",
        "target": target,
        "error": {"code": code, "message": message, "details": details or {}},
        "next_actions": [],
    }, EXIT_UNKNOWN_MUTATION
