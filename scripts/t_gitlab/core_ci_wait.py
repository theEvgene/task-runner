"""Bounded post-push CI wait pinned to one exact MR head SHA.

Read-only: GET requests only. The caller supplies the pushed SHA and a poll
budget. Absence and pending states keep polling inside that budget; terminal
failure, an unrecognised pipeline status, or head drift stop immediately.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import SCHEMA_VERSION
from .core_ci import _newest_jobs
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_OK,
    EXIT_UNKNOWN,
    SHA_RE,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    validate_sha,
)

PENDING_STATUSES = {
    "created", "pending", "running", "preparing", "waiting_for_resource",
    "waiting_for_callback", "canceling", "scheduled",
}
FAILED_STATUSES = {"failed", "canceled", "cancelled"}
SUCCESS_STATUSES = {"success"}
DEFAULT_MAX_POLLS = 1
DEFAULT_INTERVAL_SECONDS = 10


def pipeline_status_kind(status: Any) -> str:
    """Map a GitLab pipeline/job status to passed, pending, failed, or unknown."""
    value = str(status or "").strip().lower()
    if value in SUCCESS_STATUSES:
        return "passed"
    if value in PENDING_STATUSES:
        return "pending"
    if value in FAILED_STATUSES:
        return "failed"
    return "unknown"


def latest_pipeline_for_sha(
    client: GitLabClient, host: str, project: str, iid: int, sha: str
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return the newest pipeline for the exact SHA plus pagination completeness."""
    paged = client.paginate(host, f"/projects/{project}/merge_requests/{iid}/pipelines")
    same = [
        item
        for item in paged["items"]
        if isinstance(item, dict)
        and str(item.get("sha") or "").lower() == sha
        and type(item.get("id")) is int
    ]
    latest = max(same, key=lambda item: int(item["id"])) if same else None
    return latest, paged["completeness"]


def failed_jobs_for_pipeline(
    client: GitLabClient, host: str, project: str, pipeline_id: int, sha: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return newest failed jobs whose commit belongs to the pinned SHA."""
    paged = client.paginate(
        host, f"/projects/{project}/pipelines/{pipeline_id}/jobs?include_retried=true"
    )
    failed: list[dict[str, Any]] = []
    for job in _newest_jobs(paged["items"]).values():
        state = pipeline_status_kind(job.get("status"))
        if state != "failed":
            continue
        commit = job.get("commit") if isinstance(job.get("commit"), dict) else {}
        job_sha = str(commit.get("id") or "").lower()
        if job_sha and job_sha != sha:
            continue
        failed.append(
            {
                "id": job.get("id"),
                "name": job.get("name"),
                "stage": job.get("stage"),
                "status": job.get("status"),
                "allow_failure": bool(job.get("allow_failure", False)),
                "sha_verified": bool(job_sha and job_sha == sha),
                "web_url": job.get("web_url"),
                "pipeline_id": pipeline_id,
            }
        )
    return failed, paged["completeness"]


def _read_head(client: GitLabClient, host: str, project: str, iid: int) -> str:
    mr = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    raw = mr.get("sha") if isinstance(mr, dict) else None
    return str(raw).lower() if isinstance(raw, str) and SHA_RE.fullmatch(raw.lower()) else ""


def _payload(
    *,
    canonical: str,
    expected: str,
    observed_head: str | None,
    outcome: str,
    reason: str,
    observations: int,
    max_polls: int,
    interval_seconds: float,
    pipeline: dict[str, Any] | None,
    failed_jobs: list[dict[str, Any]],
    completeness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evidence: list[str] = []
    verified_jobs = [
        job for job in failed_jobs
        if job.get("sha_verified") is True and type(job.get("id")) is int
    ]
    first_failed = verified_jobs[0] if verified_jobs else None
    if first_failed is not None and pipeline is not None:
        job_id = int(first_failed["id"])
        evidence.append(
            f"t-gitlab job-log --url {canonical} --job-id {job_id} --expected-sha {expected}"
        )
        evidence.append(
            f"t-gitlab job-log --url {canonical} --job-id {job_id} --attempt-summary --expected-sha {expected}"
        )
    candidates: list[dict[str, Any]] = []
    if first_failed is not None and pipeline is not None:
        job_id = int(first_failed["id"])
        candidates.append(
            {
                "kind": "job_log",
                "command": f"t-gitlab job-log --url {canonical} --job-id {job_id} --expected-sha {expected}",
                "reason": "Read the SHA-verified failed job log",
                "args": {"url": canonical, "job_id": job_id, "expected_sha": expected},
            }
        )
        candidates.append(
            {
                "kind": "attempt_summary",
                "command": (
                    f"t-gitlab job-log --url {canonical} --job-id {job_id} "
                    f"--attempt-summary --expected-sha {expected}"
                ),
                "reason": "Read Playwright attempt evidence from the same SHA-verified job",
                "args": {
                    "url": canonical,
                    "job_id": job_id,
                    "expected_sha": expected,
                    "attempt_summary": True,
                },
            }
        )
    elif failed_jobs and pipeline is not None:
        candidates.append(
            {
                "kind": "overview",
                "command": f"t-gitlab overview --url {canonical}",
                "reason": "Pipeline failed but no failed job exposes the reviewed SHA; job evidence is unavailable",
                "args": {"url": canonical},
            }
        )
    if outcome in ("absent", "pending"):
        candidates.append(
            {
                "kind": "ci_wait",
                "command": (
                    f"t-gitlab ci-wait --url {canonical} --expected-sha {expected} "
                    f"--max-polls {max_polls} --interval-seconds {int(interval_seconds)}"
                ),
                "reason": "Re-check the exact SHA pipeline within the same bounds",
                "args": {
                    "url": canonical,
                    "expected_sha": expected,
                    "max_polls": max_polls,
                    "interval_seconds": interval_seconds,
                },
            }
        )
    if outcome == "head_drift":
        candidates.append(
            {
                "kind": "overview",
                "command": f"t-gitlab overview --url {canonical}",
                "reason": "MR head moved; prior pipeline evidence is invalidated",
                "args": {"url": canonical},
            }
        )
    return {
        "schema": SCHEMA_VERSION,
        "ok": outcome == "passed",
        "command": "ci-wait",
        "mr_url": canonical,
        "expected_sha": expected,
        "observed_head_sha": observed_head,
        "outcome": outcome,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "pipeline": pipeline,
        "failed_jobs": failed_jobs,
        "job_diagnostics": {
            "failed_job_count": len(failed_jobs),
            "failed_job_ids": [job.get("id") for job in failed_jobs if type(job.get("id")) is int],
            "sha_verified_job_ids": [job.get("id") for job in verified_jobs],
            "verified_evidence_available": bool(verified_jobs),
            "evidence_commands": evidence,
        },
        "polls": {
            "used": observations,
            "max": max_polls,
            "interval_seconds": interval_seconds,
        },
        "completeness": completeness
        or {"comprehensive": True, "truncated": False, "server_limits_hit": False, "pinned": True, "reasons": []},
        "next_actions": build_next_actions(candidates),
    }


def wait_for_pipeline(
    client: GitLabClient,
    *,
    mr_url: str,
    expected_sha: str,
    max_polls: int = DEFAULT_MAX_POLLS,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], int]:
    """Wait for the pipeline of one exact SHA within a bounded poll budget."""
    ident = parse_mr_url(mr_url)
    host, project, iid, canonical = (
        ident["host"], ident["project_encoded"], ident["iid"], ident["url"],
    )
    expected = validate_sha(expected_sha)
    if not 1 <= int(max_polls) <= 60:
        raise TGitlabError("invalid_monitor_options", "--max-polls must be 1-60", exit_code=2)
    if not 0 <= float(interval_seconds) <= 60:
        raise TGitlabError("invalid_monitor_options", "--interval-seconds must be 0-60", exit_code=2)
    max_polls = int(max_polls)
    interval_seconds = float(interval_seconds)

    observations = 0
    last: dict[str, Any] | None = None
    while observations < max_polls:
        observations += 1
        observed_head = _read_head(client, host, project, iid)
        if not observed_head:
            return _payload(
                canonical=canonical, expected=expected, observed_head=None,
                outcome="unknown", reason="mr_head_unavailable", observations=observations,
                max_polls=max_polls, interval_seconds=interval_seconds,
                pipeline=None, failed_jobs=[],
            ), EXIT_UNKNOWN
        if observed_head != expected:
            return _payload(
                canonical=canonical, expected=expected, observed_head=observed_head,
                outcome="head_drift", reason="head_sha_changed", observations=observations,
                max_polls=max_polls, interval_seconds=interval_seconds,
                pipeline=None, failed_jobs=[],
            ), EXIT_BLOCKED

        pipeline, page_completeness = latest_pipeline_for_sha(client, host, project, iid, expected)
        if not page_completeness.get("comprehensive", True):
            return _payload(
                canonical=canonical, expected=expected, observed_head=observed_head,
                outcome="unknown", reason="pipeline_list_incomplete", observations=observations,
                max_polls=max_polls, interval_seconds=interval_seconds,
                pipeline=None, failed_jobs=[],
                completeness={
                    "comprehensive": False,
                    "truncated": bool(page_completeness.get("truncated")),
                    "server_limits_hit": bool(page_completeness.get("server_limits_hit")),
                    "pinned": True,
                    "reasons": [f"pipelines:{reason}" for reason in (page_completeness.get("reasons") or [])],
                },
            ), EXIT_UNKNOWN
        if pipeline is None:
            last = _payload(
                canonical=canonical, expected=expected, observed_head=observed_head,
                outcome="absent", reason="no_pipeline_for_sha", observations=observations,
                max_polls=max_polls, interval_seconds=interval_seconds,
                pipeline=None, failed_jobs=[],
            )
        else:
            pipeline_id = int(pipeline["id"])
            detail = client.get(host, f"/projects/{project}/pipelines/{pipeline_id}")
            detail_ok = (
                isinstance(detail, dict)
                and type(detail.get("id")) is int
                and int(detail["id"]) == pipeline_id
                and isinstance(detail.get("sha"), str)
                and detail["sha"].lower() == expected
            )
            if not detail_ok:
                return _payload(
                    canonical=canonical, expected=expected, observed_head=observed_head,
                    outcome="unknown", reason="pipeline_identity_or_sha_unverified",
                    observations=observations, max_polls=max_polls,
                    interval_seconds=interval_seconds, pipeline=None, failed_jobs=[],
                ), EXIT_UNKNOWN
            status = str(detail.get("status") or pipeline.get("status") or "")
            kind = pipeline_status_kind(status)
            summary = {
                "id": pipeline_id,
                "sha": expected,
                "status": status,
                "web_url": detail.get("web_url") or pipeline.get("web_url"),
            }
            if kind != "pending" or max_polls == 1:
                after_head = _read_head(client, host, project, iid)
                if not after_head:
                    return _payload(
                        canonical=canonical, expected=expected, observed_head=None,
                        outcome="unknown", reason="mr_head_unavailable", observations=observations,
                        max_polls=max_polls, interval_seconds=interval_seconds,
                        pipeline=summary, failed_jobs=[],
                    ), EXIT_UNKNOWN
                if after_head != expected:
                    return _payload(
                        canonical=canonical, expected=expected, observed_head=after_head,
                        outcome="head_drift", reason="head_sha_changed", observations=observations,
                        max_polls=max_polls, interval_seconds=interval_seconds,
                        pipeline=summary, failed_jobs=[],
                    ), EXIT_BLOCKED
            if kind == "passed":
                return _payload(
                    canonical=canonical, expected=expected, observed_head=observed_head,
                    outcome="passed", reason="pipeline_success", observations=observations,
                    max_polls=max_polls, interval_seconds=interval_seconds,
                    pipeline=summary, failed_jobs=[],
                ), EXIT_OK
            if kind == "failed":
                failed_jobs, jobs_completeness = failed_jobs_for_pipeline(
                    client, host, project, pipeline_id, expected
                )
                from .ci_provenance import pipeline_tree
                children, tree_reasons = pipeline_tree(client, host, project, pipeline_id, expected)
                jobs_completeness = {**jobs_completeness, "reasons": list(jobs_completeness.get("reasons") or [])}
                for child_id in children:
                    if child_id == pipeline_id:
                        continue
                    extra, complete = failed_jobs_for_pipeline(client, host, project, child_id, expected)
                    failed_jobs.extend(extra)
                    if not complete.get("comprehensive"):
                        tree_reasons.append(f"child_{child_id}:jobs_incomplete")
                if tree_reasons:
                    jobs_completeness["comprehensive"] = False
                    jobs_completeness["reasons"].extend(tree_reasons)
                after_head = _read_head(client, host, project, iid)
                if after_head != expected:
                    return _payload(canonical=canonical, expected=expected, observed_head=after_head or None,
                        outcome="head_drift" if after_head else "unknown", reason="head_sha_changed" if after_head else "mr_head_unavailable",
                        observations=observations, max_polls=max_polls, interval_seconds=interval_seconds,
                        pipeline=summary, failed_jobs=[]), EXIT_BLOCKED if after_head else EXIT_UNKNOWN
                return _payload(
                    canonical=canonical, expected=expected, observed_head=observed_head,
                    outcome="failed", reason="pipeline_failed", observations=observations,
                    max_polls=max_polls, interval_seconds=interval_seconds,
                    pipeline=summary, failed_jobs=failed_jobs,
                    completeness={
                        "comprehensive": bool(jobs_completeness.get("comprehensive")),
                        "truncated": bool(jobs_completeness.get("truncated")),
                        "server_limits_hit": bool(jobs_completeness.get("server_limits_hit")),
                        "pinned": True,
                        "reasons": [f"jobs:{reason}" for reason in (jobs_completeness.get("reasons") or [])],
                    },
                ), EXIT_BLOCKED
            if kind == "pending":
                last = _payload(
                    canonical=canonical, expected=expected, observed_head=observed_head,
                    outcome="pending", reason="pipeline_pending", observations=observations,
                    max_polls=max_polls, interval_seconds=interval_seconds,
                    pipeline=summary, failed_jobs=[],
                )
            else:
                return _payload(
                    canonical=canonical, expected=expected, observed_head=observed_head,
                    outcome="unknown", reason=f"pipeline_status_{status or 'missing'}",
                    observations=observations, max_polls=max_polls,
                    interval_seconds=interval_seconds, pipeline=summary, failed_jobs=[],
                ), EXIT_UNKNOWN
        if observations < max_polls and interval_seconds > 0:
            sleep(interval_seconds)
    assert last is not None
    code = EXIT_BLOCKED if last["outcome"] == "failed" else EXIT_UNKNOWN
    return last, code
