"""Read-only, same-project parent/child pipeline identity evidence."""
from __future__ import annotations

from .models import EXIT_BLOCKED, TGitlabError

MAX_PIPELINES = 32


def complete_page(client, host, path):
    page = client.paginate(host, path)
    if not page["completeness"].get("comprehensive"):
        raise TGitlabError("pipeline_provenance_incomplete",
                           "Pipeline membership pagination is incomplete", exit_code=EXIT_BLOCKED)
    return page["items"]


def pipeline_tree(client, host, project, parent_id, sha):
    """Walk verified downstream pipelines. Unknown edges are reported, not guessed.

    Project-scoped detail endpoints must prove each child ID and exact SHA.
    Cross-project edges cannot authorize this project's job-artifact endpoint.
    """
    prefix = f"/projects/{project}/pipelines"
    pending = [(parent_id, None)]
    nodes = {}
    reasons = []
    while pending:
        pid, upstream = pending.pop(0)
        if pid in nodes or len(nodes) >= MAX_PIPELINES:
            reasons.append("pipeline_cycle_or_limit")
            continue
        try:
            detail = client.get(host, f"{prefix}/{pid}")
            if (not isinstance(detail, dict) or type(detail.get("id")) is not int
                    or detail["id"] != pid or str(detail.get("sha") or "").lower() != sha):
                reasons.append(f"pipeline_{pid}:identity_unverified")
                continue
            nodes[pid] = {"id": pid, "upstream_id": upstream, "sha": sha,
                          "status": detail.get("status"), "project_id": detail.get("project_id")}
            bridges = complete_page(client, host, f"{prefix}/{pid}/bridges")
        except TGitlabError as exc:
            reasons.append(f"pipeline_{pid}:{exc.code}")
            continue
        # A newer bridge attempt supersedes an older one of the same name.
        newest = {}
        for bridge in bridges:
            if not isinstance(bridge, dict) or not bridge.get("name") or type(bridge.get("id")) is not int:
                reasons.append(f"pipeline_{pid}:bridge_identity_unverified")
                continue
            name = bridge["name"]
            if name not in newest or bridge["id"] > newest[name]["id"]:
                newest[name] = bridge
        for bridge in newest.values():
            child = bridge.get("downstream_pipeline")
            if child is None:
                continue
            if (not isinstance(child, dict) or type(child.get("id")) is not int
                    or child["id"] <= 0 or (child.get("sha") and str(child["sha"]).lower() != sha)
                    or (child.get("project_id") is not None
                        and child["project_id"] != detail.get("project_id"))):
                reasons.append(f"pipeline_{pid}:downstream_identity_unverified")
                continue
            pending.append((child["id"], pid))
    return nodes, reasons


def prove_job(client, host, project, parent_id, sha, job_id):
    """Require a fully observed tree and exact job/pipeline/SHA membership."""
    nodes, reasons = pipeline_tree(client, host, project, parent_id, sha)
    if reasons:
        raise TGitlabError("pipeline_provenance_incomplete", "Parent/child pipeline evidence is incomplete",
                           exit_code=EXIT_BLOCKED, details={"reasons": reasons})
    job = client.get(host, f"/projects/{project}/jobs/{job_id}")
    if not isinstance(job, dict):
        job = {}
    pipe = job.get("pipeline") or {}
    commit = job.get("commit") or {}
    pid = pipe.get("id") if isinstance(pipe, dict) else None
    if (type(job.get("id")) is not int or job["id"] != job_id
            or type(pid) is not int or pid not in nodes
            or not isinstance(commit, dict) or str(commit.get("id") or "").lower() != sha):
        raise TGitlabError("job_provenance_unverified", "Job is not proven on the current MR pipeline tree",
                           exit_code=EXIT_BLOCKED)
    jobs = complete_page(client, host, f"/projects/{project}/pipelines/{pid}/jobs?include_retried=true")
    matching = [j for j in jobs if isinstance(j, dict) and type(j.get("id")) is int and j["id"] == job_id]
    if (len(matching) != 1 or not isinstance(matching[0].get("commit"), dict)
            or str(matching[0]["commit"].get("id") or "").lower() != sha):
        raise TGitlabError("job_provenance_unverified", "Job membership or commit not verified",
                           exit_code=EXIT_BLOCKED)
    return {"parent_pipeline_id": parent_id, "pipeline_id": pid,
            "child_pipeline_id": pid if pid != parent_id else None,
            "upstream_pipeline_id": nodes[pid]["upstream_id"], "job_id": job_id}
