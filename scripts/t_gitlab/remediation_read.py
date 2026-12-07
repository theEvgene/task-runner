"""Read-only remediation evidence; decisions about addressed content stay explicit."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import SCHEMA_VERSION
from .core_ci_wait import latest_pipeline_for_sha
from .core_merge import assess_merge
from .models import EXIT_BLOCKED, EXIT_INCOMPLETE, parse_mr_url
from .remediation_guard import discussion_digest

MAX_ACTIONS = 20


def remediation_overview(client: Any, *, mr_url: str, expected_sha: str,
                         profile_file: str, profile_sha256: str) -> tuple[dict[str, Any], int]:
    ident = parse_mr_url(mr_url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    mr, blockers, evidence = assess_merge(client, mr_url=mr_url, expected_sha=expected_sha,
                                          profile_file=profile_file, profile_sha256=profile_sha256)
    if not evidence["approvals"].get("approvers"):
        blockers.append({"code": "remediation_approval_required", "detail": "No current approval"})
    paged = client.paginate(host, f"/projects/{project}/merge_requests/{iid}/discussions")
    complete = paged.get("completeness", {}).get("comprehensive") is True
    discussions = []
    for disc in paged.get("items", []):
        digest = discussion_digest(disc)
        if any(note.get("resolvable") is True and note.get("resolved") is False for note in disc["notes"]):
            discussions.append({"id": disc["id"], "sha256": digest, "addressed": False})
    pipeline, proof = latest_pipeline_for_sha(client, host, project, iid, expected_sha)
    complete = complete and proof.get("comprehensive") is True
    jobs = []
    if pipeline is not None:
        pipeline_id = pipeline["id"]
        attempts = client.paginate(host, f"/projects/{project}/pipelines/{pipeline_id}/jobs?include_retried=true")
        complete = complete and attempts.get("completeness", {}).get("comprehensive") is True
        latest: dict[str, dict[str, Any]] = {}
        for job in attempts.get("items", []):
            if not isinstance(job, dict) or type(job.get("id")) is not int or not isinstance(job.get("name"), str):
                complete = False
                continue
            previous = latest.get(job["name"])
            if previous is None or job["id"] > previous["id"]:
                latest[job["name"]] = job
        for job in sorted(latest.values(), key=lambda value: value["id"]):
            if job.get("status") == "failed" and job.get("retried") is not True:
                jobs.append({"id": job["id"], "pipeline_id": pipeline_id, "safe_to_retry": False})
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    if not isinstance(after, dict) or after.get("sha") != expected_sha or after.get("state") != "opened":
        blockers.append({"code": "head_drift", "detail": {"expected": expected_sha,
                         "observed": after.get("sha") if isinstance(after, dict) else None}})
    if not complete:
        blockers.append({"code": "remediation_evidence_incomplete", "detail": "Pagination incomplete"})
    guarded = {"head_drift", "not_open", "remediation_evidence_incomplete",
               "required_ci_unavailable", "discussions_incomplete"}
    valid_snapshot = not any(item["code"] in guarded for item in blockers)
    selected_discussions = discussions[:MAX_ACTIONS]
    selected_jobs = jobs[:MAX_ACTIONS - len(selected_discussions)]
    return {
        "schema": SCHEMA_VERSION, "command": "remediation-overview", "ok": valid_snapshot,
        "mr_url": mr_url, "expected_sha": expected_sha, "observed_sha": mr.get("sha"),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "ready": not blockers, "blockers": blockers, "evidence": evidence,
        "decisions_template": {"schema": "t-gitlab-remediation/1", "mr_url": mr_url,
                               "expected_sha": expected_sha, "discussions": selected_discussions,
                               "jobs": selected_jobs},
        "candidate_counts": {"discussions": len(discussions), "jobs": len(jobs), "action_limit": MAX_ACTIONS,
                             "omitted": len(discussions) + len(jobs) - len(selected_discussions) - len(selected_jobs)},
        "next_actions": [],
    }, 0 if valid_snapshot else EXIT_INCOMPLETE if not complete else EXIT_BLOCKED
