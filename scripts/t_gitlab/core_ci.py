"""CI pipeline overview, separate sanitized job trace reads, and verified job retry."""

from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path
from threading import Thread
from collections.abc import Callable
from typing import Any

from .attempt_summary import store_attempt_summary, store_job_trace
from .overview_readiness import parse_approvers, readiness, summarize_discussion_threads
from . import SCHEMA_VERSION
from .chunks import bound_log_tail, write_chunks
from .ci_retry import prewrite_snapshot_job_retry, reconcile_job_retry, retry_job
from .gitlab_client import GitLabClient, encode_project
from .devplatform import corporate_approvals, read_approvals
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    SHA_RE,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    redact_secrets,
    strip_ansi,
    validate_host,
    validate_job_id,
    validate_project_path,
    validate_sha,
)

FAILED_JOB_PREVIEW_LIMIT = 25
FAILED_ID_PREVIEW_LIMIT = 50


def _newest_jobs(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    newest: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not isinstance(job, dict) or not job.get("name"):
            continue
        name = str(job["name"])
        try:
            jid_raw = job.get("id")
            if isinstance(jid_raw, bool) or jid_raw is None:
                continue
            jid = int(jid_raw)
            prev_raw = newest[name].get("id") if name in newest else -1
            prev_id = int(prev_raw) if prev_raw is not None and not isinstance(prev_raw, bool) else -1
        except (TypeError, ValueError):
            continue
        if name not in newest or jid > prev_id:
            newest[name] = job
    return newest


def _merge_completeness(target: dict[str, Any], part: dict[str, Any], prefix: str) -> None:
    if not part.get("comprehensive", True):
        target["comprehensive"] = False
    if part.get("truncated"):
        target["truncated"] = True
    if part.get("server_limits_hit"):
        target["server_limits_hit"] = True
    for r in part.get("reasons") or []:
        target["reasons"].append(f"{prefix}:{r}")


def _parallel_reads(first: Callable, *others: Callable) -> tuple:
    """Run at most four reads including the caller. Consume errors in input order."""
    def run(read, result):
        try:
            result.set_result(read())
        except BaseException as exc:
            result.set_exception(exc)

    threads = []
    results = []
    try:
        for read in others:
            result = Future()
            results.append(result)
            thread = Thread(target=run, args=(read, result))
            try:
                thread.start()
            except RuntimeError:
                # A thread limit must never cause a request to be retried.
                run(read, result)
            else:
                threads.append(thread)
        return (first(), *(result.result() for result in results))
    finally:
        for thread in threads:
            thread.join()


def read_overview(
    client: GitLabClient,
    *,
    mr_url: str,
    chunk_dir: str | Path | None = None,
    include_advisory: bool = True,
    handle_prefix: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Return compact MR summary, approvals, pinned CI pipeline, and unresolved thread count (no bodies)."""
    ident = parse_mr_url(mr_url)
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    if not isinstance(mr, dict) or not mr.get("sha"):
        raise TGitlabError("mr_unavailable", f"Merge request !{iid} metadata or head SHA unavailable", exit_code=EXIT_BLOCKED)
    sha = str(mr["sha"]).lower()

    base = f"/projects/{proj}/merge_requests/{iid}"

    def approvals():
        try:
            return read_approvals(client, host, proj, iid, sha), None
        except TGitlabError as exc:
            return None, exc.code

    def rules():
        try:
            return client.get(host, f"{base}/approval_state")
        except TGitlabError:
            return None

    (approvals_raw, approval_error), rules_raw, disc_paged, pipe_paged = _parallel_reads(
        approvals,
        rules,
        lambda: client.paginate(host, f"{base}/discussions"),
        lambda: client.paginate(host, f"{base}/pipelines"),
    )
    approved_by, approvers_valid = parse_approvers(approvals_raw)

    completeness: dict[str, Any] = {"comprehensive": True, "truncated": False, "server_limits_hit": False, "pinned": True, "reasons": []}

    _merge_completeness(completeness, disc_paged["completeness"], "discussions")
    disc_summary, disc_ok, disc_reasons = summarize_discussion_threads(disc_paged["items"], disc_paged["completeness"])
    for r in disc_reasons:
        completeness["reasons"].append(f"discussions:{r}")
    if not disc_ok:
        completeness["comprehensive"] = False

    _merge_completeness(completeness, pipe_paged["completeness"], "pipelines")
    pipelines = [
        p
        for p in pipe_paged["items"]
        if str(p.get("sha") or "").lower() == sha and type(p.get("id")) is int
    ]
    latest_pipe = max(pipelines, key=lambda p: int(p["id"])) if pipelines else None

    failed_jobs: list[dict[str, Any]] = []
    failed_triggers: list[dict[str, Any]] = []
    failed_jobs_chunks: dict[str, Any] | None = None
    pipeline_summary: dict[str, Any] | None = None
    next_candidates: list[dict[str, Any]] = []

    if latest_pipe is None:
        next_candidates.append(
            {
                "kind": "overview",
                "command": f"t-gitlab overview --url {canonical}",
                "reason": "No pipeline exists for current head SHA yet; re-check shortly",
                "args": {"url": canonical},
            }
        )
    else:
        pid = int(latest_pipe["id"])
        pipeline_path = f"/projects/{proj}/pipelines/{pid}"
        pdetail, jobs_paged, trig_paged = _parallel_reads(
            lambda: client.get(host, pipeline_path),
            lambda: client.paginate(host, f"{pipeline_path}/jobs?include_retried=true"),
            lambda: client.paginate(host, f"{pipeline_path}/trigger_jobs"),
        )
        pdetail_ok = (
            isinstance(pdetail, dict)
            and type(pdetail.get("id")) is int
            and int(pdetail["id"]) == pid
            and bool(pdetail.get("sha"))
            and str(pdetail["sha"]).lower() == sha
        )
        if not pdetail_ok:
            completeness["comprehensive"] = False
            completeness["pinned"] = False
            completeness["reasons"].append("pipeline:identity_or_sha_unverified")

        _merge_completeness(completeness, jobs_paged["completeness"], "jobs")
        newest = _newest_jobs(jobs_paged["items"])
        missing_sha_jobs = 0
        for job in newest.values():
            j_sha = str(((job.get("commit") or {}).get("id")) or "").lower() if isinstance(job.get("commit"), dict) else ""
            if j_sha and j_sha != sha:
                completeness["comprehensive"] = False
                completeness["pinned"] = False
                completeness["reasons"].append(f"job_{job.get('id')}:sha_mismatch")
                continue
            sha_verified = bool(j_sha and j_sha == sha)
            if not sha_verified:
                completeness["comprehensive"] = False
                completeness["pinned"] = False
                missing_sha_jobs += 1
                if missing_sha_jobs <= 10:
                    completeness["reasons"].append(f"job_{job.get('id')}:sha_missing")
            if str(job.get("status") or "").lower() == "failed":
                failed_jobs.append(
                    {
                        "id": job.get("id"),
                        "name": job.get("name"),
                        "stage": job.get("stage"),
                        "allow_failure": bool(job.get("allow_failure", False)),
                        "status": job.get("status"),
                        "sha_verified": sha_verified,
                        "web_url": job.get("web_url"),
                        "pipeline_id": pid,
                    }
                )
        if missing_sha_jobs > 10:
            completeness["reasons"].append(f"jobs_missing_sha_total:{missing_sha_jobs}")

        triggers: list[dict[str, Any]] = []
        trig_reasons = trig_paged["completeness"].get("reasons") or []
        if trig_paged["completeness"]["comprehensive"]:
            triggers = trig_paged["items"]
        elif any("gitlab_not_found" in r for r in trig_reasons):
            bridges_paged = client.paginate(host, f"/projects/{proj}/pipelines/{pid}/bridges")
            if bridges_paged["completeness"]["comprehensive"]:
                triggers = bridges_paged["items"]
            elif not any("gitlab_not_found" in r for r in (bridges_paged["completeness"].get("reasons") or [])):
                _merge_completeness(completeness, bridges_paged["completeness"], "bridges")
        else:
            _merge_completeness(completeness, trig_paged["completeness"], "trigger_jobs")

        for trig in _newest_jobs(triggers).values():
            if str(trig.get("status") or "").lower() == "failed":
                failed_triggers.append(
                    {
                        "id": trig.get("id"),
                        "name": trig.get("name"),
                        "stage": trig.get("stage"),
                        "allow_failure": bool(trig.get("allow_failure", False)),
                        "status": trig.get("status"),
                        "kind": "trigger",
                        "web_url": trig.get("web_url"),
                        "pipeline_id": pid,
                    }
                )

        all_failed_job_ids = [j["id"] for j in failed_jobs if type(j.get("id")) is int]
        all_failed_trig_ids = [t["id"] for t in failed_triggers if type(t.get("id")) is int]
        pipeline_summary = {
            "id": pid,
            "sha": sha,
            "status": (pdetail or latest_pipe).get("status"),
            "web_url": (pdetail or latest_pipe).get("web_url"),
            "total_latest_jobs": len(newest),
            "trigger_jobs_count": len(triggers),
            "total_failed_jobs": len(failed_jobs),
            "failed_job_ids": all_failed_job_ids[:FAILED_ID_PREVIEW_LIMIT],
            "failed_job_ids_truncated": len(all_failed_job_ids) > FAILED_ID_PREVIEW_LIMIT,
            "failed_triggers_count": len(failed_triggers),
            "failed_trigger_ids": all_failed_trig_ids[:FAILED_ID_PREVIEW_LIMIT],
        }
        if len(failed_jobs) > FAILED_JOB_PREVIEW_LIMIT or len(failed_triggers) > FAILED_JOB_PREVIEW_LIMIT:
            failed_jobs_chunks = write_chunks(
                kind="overview-failed-jobs",
                payload=[*failed_jobs, *failed_triggers],
                chunk_dir=chunk_dir,
                handle=f"ovjobs-{handle_prefix}" if handle_prefix else None,
                metadata={"mr_url": canonical, "pipeline_id": pid, "sha": sha},
            )
            next_candidates.append(
                {
                    "kind": "read_chunk",
                    "command": f"t-gitlab read-chunk --handle {failed_jobs_chunks['handle']} --chunk 1",
                    "reason": "Read complete failed job and trigger records chunk by chunk",
                    "args": {"handle": failed_jobs_chunks["handle"], "chunk": 1},
                }
            )
        first_fail = next((j for j in failed_jobs if type(j.get("id")) is int and j.get("sha_verified") is True), None)
        if first_fail is not None and completeness["pinned"]:
            fid = int(first_fail["id"])
            next_candidates.append(
                {
                    "kind": "job_log",
                    "command": f"t-gitlab job-log --url {canonical} --job-id {fid}",
                    "reason": "Inspect failed job trace separately",
                    "args": {"url": canonical, "job_id": fid},
                }
            )
            next_candidates.append(
                {
                    "kind": "job_retry",
                    "command": f"t-gitlab job-retry --url {canonical} --job-id {fid}",
                    "reason": "Retry failed job and confirm new attempt",
                    "args": {"url": canonical, "job_id": fid},
                }
            )

    mr_after = client.get(host, f"/projects/{proj}/merge_requests/{iid}")
    after_sha = str((mr_after or {}).get("sha") or "").lower() if isinstance(mr_after, dict) else ""
    if not after_sha or after_sha != sha:
        completeness["comprehensive"] = False
        completeness["pinned"] = False
        completeness["reasons"].append(f"mr_sha_changed_during_overview:{sha}->{after_sha}")
        disc_summary = {
            "status": "unknown",
            "complete": False,
            "has_unresolved": None,
            "unresolved_count": None,
            "resolvable_count": None,
            "total_discussions_seen": len(disc_paged["items"]),
        }
        next_candidates = [
            {"kind": "overview", "command": f"t-gitlab overview --url {canonical}", "reason": "MR revision changed during overview; re-fetch overview", "args": {"url": canonical}}
        ]

    approval_evidence, mergeability = readiness(mr, mr_after, sha, after_sha, approved_by, approvers_valid, rules_raw)
    if corporate_approvals(host):
        approval_evidence["source"] = "devplatform"
        approval_evidence["request_id"] = (approvals_raw or {}).get("request_id")
        if approval_error:
            approval_evidence["read_error"] = approval_error
            completeness["comprehensive"] = False
            completeness["reasons"].append(approval_error)
            if sha == after_sha:
                approval_evidence["reason"] = approval_error

    if disc_summary.get("has_unresolved") is not False:
        next_candidates.append(
            {"kind": "discussions", "command": f"t-gitlab discussions --url {canonical} --unresolved", "reason": "Inspect unresolved discussions", "args": {"url": canonical, "unresolved": True}}
        )
    next_candidates.append(
        {"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Inspect full MR diff", "args": {"url": canonical}}
    )

    exit_code = EXIT_OK if completeness["comprehensive"] else EXIT_INCOMPLETE
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": completeness["comprehensive"],
        "command": "overview",
        "mr_url": canonical,
        "mr": {
            "iid": iid,
            "title": mr.get("title"),
            "state": mr.get("state"),
            "draft": mr.get("draft"),
            "sha": sha,
            "source_branch": mr.get("source_branch"),
            "target_branch": mr.get("target_branch"),
            "merge_status": mr.get("detailed_merge_status") or mr.get("merge_status"),
            "squash": mr.get("squash"),
            "remove_source_branch": mr.get("force_remove_source_branch", mr.get("remove_source_branch")),
            "approved_by": approval_evidence["approvers"] if corporate_approvals(host) else approved_by,
        },
        "discussions": disc_summary,
        "approval_evidence": approval_evidence,
        "mergeability": mergeability,
        "pipeline": pipeline_summary,
        "failed_jobs": failed_jobs[:FAILED_JOB_PREVIEW_LIMIT],
        "failed_jobs_truncated": len(failed_jobs) > FAILED_JOB_PREVIEW_LIMIT,
        "completeness": completeness,
        "next_actions": build_next_actions(next_candidates),
    }
    if failed_triggers:
        payload["failed_triggers"] = failed_triggers[:FAILED_JOB_PREVIEW_LIMIT]
        payload["failed_triggers_truncated"] = len(failed_triggers) > FAILED_JOB_PREVIEW_LIMIT
    if failed_jobs_chunks is not None:
        payload["failed_jobs_chunks"] = failed_jobs_chunks
    if not completeness["comprehensive"]:
        payload["error"] = {
            "code": "incomplete_overview",
            "message": "MR overview discussions, pipeline, or job evidence is incomplete or unpinned",
            "hint": "Inspect completeness.reasons",
            "details": completeness,
        }
    if include_advisory:
        from . import mr_advisory

        diagnostics = mr_advisory.collect(
            client,
            canonical,
            mr_after if isinstance(mr_after, dict) else mr,
            approvals=approvals_raw,
            discussions=disc_paged["items"],
            discussions_completeness=disc_paged["completeness"],
            pipeline=latest_pipe,
            pipeline_completeness=pipe_paged["completeness"],
        )
        if diagnostics is not None:
            payload["diagnostics"] = diagnostics
    return payload, exit_code


def read_job_log(
    client: GitLabClient,
    *,
    job_id: int,
    mr_url: str | None = None,
    host: str | None = None,
    project: str | None = None,
    expected_sha: str | None = None,
    chunk_dir: str | Path | None = None,
    handle_prefix: str | None = None,
    attempt_summary: bool = False,
) -> tuple[dict[str, Any], int]:
    """Fetch raw job trace separately with SHA verification, ANSI strip, secret redaction, and chunks."""
    clean_jid = validate_job_id(job_id)
    pinned_sha = validate_sha(expected_sha) if expected_sha else None
    canonical_mr: str | None = None
    if mr_url:
        if host or project:
            raise TGitlabError("conflicting_scope_options", "Pass either --url or --host/--project, not both", exit_code=EXIT_INVALID)
        ident = parse_mr_url(mr_url)
        resolved_host, proj_enc, canonical_mr = ident["host"], ident["project_encoded"], ident["url"]
        mr = client.get(resolved_host, f"/projects/{proj_enc}/merge_requests/{ident['iid']}")
        mr_sha = mr.get("sha") if isinstance(mr, dict) else None
        if not isinstance(mr_sha, str) or not SHA_RE.fullmatch(mr_sha.lower()):
            raise TGitlabError("mr_unavailable", f"MR !{ident['iid']} head SHA unavailable", exit_code=EXIT_BLOCKED)
        mr_sha = mr_sha.lower()
        if pinned_sha and mr_sha != pinned_sha:
            raise TGitlabError(
                "job_sha_mismatch",
                f"MR !{ident['iid']} head SHA is {mr_sha}, expected {pinned_sha}",
                exit_code=EXIT_BLOCKED,
                details={"expected_sha": pinned_sha, "observed_sha": mr_sha, "job_id": clean_jid},
            )
        pinned_sha = mr_sha
    else:
        if not host or not project:
            raise TGitlabError("missing_project_scope", "Pass --url or both --host and --project for job-log", exit_code=EXIT_INVALID)
        resolved_host = validate_host(host)
        proj_enc = encode_project(validate_project_path(project))

    if attempt_summary and not pinned_sha:
        raise TGitlabError("expected_sha_required", "Attempt summary requires --expected-sha for project scope", exit_code=EXIT_INVALID)

    job = client.get(resolved_host, f"/projects/{proj_enc}/jobs/{clean_jid}")
    if not isinstance(job, dict) or not job.get("id"):
        raise TGitlabError("job_not_found", f"Job {clean_jid} not found", exit_code=EXIT_BLOCKED)
    if type(job["id"]) is not int or job["id"] != clean_jid:
        raise TGitlabError("job_id_mismatch", f"GitLab did not return job {clean_jid}", exit_code=EXIT_BLOCKED)
    commit = job.get("commit")
    job_sha = commit.get("id") if isinstance(commit, dict) else None
    observed_sha = job_sha.lower() if isinstance(job_sha, str) and SHA_RE.fullmatch(job_sha.lower()) else ""
    if pinned_sha:
        next_c = [{"kind": "overview", "command": f"t-gitlab overview --url {canonical_mr}", "reason": "Inspect current head SHA pipeline", "args": {"url": canonical_mr}}] if canonical_mr else []
        if not observed_sha:
            raise TGitlabError(
                "job_sha_unverifiable",
                f"Job {clean_jid} has no commit SHA to verify against expected {pinned_sha}",
                exit_code=EXIT_BLOCKED,
                details={"expected_sha": pinned_sha, "observed_sha": None, "job_id": clean_jid},
                next_actions=next_c,
            )
        if observed_sha != pinned_sha:
            raise TGitlabError(
                "job_sha_mismatch",
                f"Job {clean_jid} belongs to SHA {observed_sha}, expected {pinned_sha}",
                exit_code=EXIT_BLOCKED,
                details={"expected_sha": pinned_sha, "observed_sha": observed_sha, "job_id": clean_jid},
                next_actions=next_c,
            )

    raw_trace = client.get_text(resolved_host, f"/projects/{proj_enc}/jobs/{clean_jid}/trace")
    cleaned = redact_secrets(strip_ansi(raw_trace))
    lines = cleaned.splitlines()
    tail_preview, tail_truncated = bound_log_tail(lines)

    chunk_key = handle_prefix or str(clean_jid)
    chunks_info = store_job_trace(cleaned, chunk_dir, chunk_key, clean_jid, observed_sha, job.get("name"))

    next_candidates: list[dict[str, Any]] = [
        {
            "kind": "read_chunk",
            "command": f"t-gitlab read-chunk --handle {chunks_info['handle']} --chunk 1",
            "reason": "Read full sanitized job trace chunk by chunk",
            "args": {"handle": chunks_info["handle"], "chunk": 1},
        }
    ]
    if str(job.get("status") or "").lower() == "failed":
        target_arg = f"--url {canonical_mr}" if canonical_mr else f"--host {resolved_host} --project {project}"
        next_candidates.append(
            {
                "kind": "job_retry",
                "command": f"t-gitlab job-retry {target_arg} --job-id {clean_jid}",
                "reason": "Retry this failed job",
                "args": {"job_id": clean_jid, **({"url": canonical_mr} if canonical_mr else {"host": resolved_host, "project": project})},
            }
        )

    result = {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "job-log",
        "scope": "mr" if canonical_mr else "project",
        "job": {
            "id": clean_jid,
            "name": job.get("name"),
            "stage": job.get("stage"),
            "status": job.get("status"),
            "sha": observed_sha or None,
            "sha_verified": bool(pinned_sha and observed_sha == pinned_sha),
            "web_url": job.get("web_url"),
        },
        "summary": {
            "line_count": len(lines),
            "byte_count": len(cleaned.encode("utf-8")),
            "tail_truncated": tail_truncated,
            "ansi_stripped": True,
            "secrets_redacted": True,
        },
        "tail_preview": tail_preview,
        "completeness": {"comprehensive": True, "truncated": False, "server_limits_hit": False, "reasons": []},
        "chunks": chunks_info,
        "next_actions": build_next_actions(next_candidates),
    }
    if attempt_summary:
        result["attempt_summary"] = store_attempt_summary(cleaned, chunk_dir, chunk_key, clean_jid, observed_sha)
    return result, EXIT_OK
