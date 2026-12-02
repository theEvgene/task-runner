#!/usr/bin/env python3
"""Read-only strict gate for one MR head SHA with declared required checks.

Single-shot read of the pinned SHA: finds the newest pipeline for that
SHA, checks every required parent job and required child (bridge)
pipeline, and never infers success from an unchecked run. A green parent
with a missing required check is ``missing_required_check``, never
``passed``. A retried job is read by its highest numeric id, so the
newest attempt decides and a superseded attempt is never reported.

The receipt carries names, statuses, notes, and URLs only: no tokens
and no job-log text. All GitLab reads go through the injected ``get``
callable; there is no network or mutation here.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote


class GateInputError(ValueError):
    """Bad input or unusable profile; fail closed before any GitLab read."""


class GitlabUnavailable(RuntimeError):
    """A GitLab read failed; the caller reports ``unavailable``."""


PROFILE_SCHEMA = "pipeline-observer-checks/1"

SUCCESS = {"success"}
FAILURES = {"failed"}
CANCELED = {"canceled"}
SKIPPED = {"skipped"}
MANUAL = {"manual"}
TERMINAL = SUCCESS | FAILURES | CANCELED | SKIPPED | MANUAL
PENDING = {"created", "pending", "running", "preparing",
           "waiting_for_resource", "scheduled"}

MR_URL_RE = re.compile(
    r"^(?P<scheme>https?)://(?P<host>[^/]+)/(?P<project>.+?)"
    r"/-/merge_requests/(?P<iid>\d+)(?:/(?:diffs|pipelines|commits))?/?$"
)


def parse_mr_url(url: str) -> dict[str, Any]:
    match = MR_URL_RE.match((url or "").strip())
    if not match:
        raise GateInputError(
            "not a full MR URL; expected "
            "https://<host>/<group>/<project>/-/merge_requests/<iid>"
        )
    project = match.group("project")
    return {
        "scheme": match.group("scheme"),
        "host": match.group("host"),
        "project_path": project,
        "project_encoded": quote(project, safe=""),
        "iid": int(match.group("iid")),
    }


def canonical_url(url: str) -> str:
    part = parse_mr_url(url)
    return (
        f"{part['scheme']}://{part['host']}/{part['project_path']}"
        f"/-/merge_requests/{part['iid']}"
    )


def normalize_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    # Strict gate: a profile must declare at least one required check.
    # An empty profile would make ``passed`` vacuous (zero checks green),
    # so it fails closed instead of green-lighting any green parent.
    if profile is None:
        raise GateInputError(
            "required-check profile is required: declare at least one "
            "required job or child pipeline")
    if not isinstance(profile, dict):
        raise GateInputError("required-check profile must be a JSON object")
    if profile.get("schema", PROFILE_SCHEMA) != PROFILE_SCHEMA:
        raise GateInputError(
            f"required-check profile schema must be {PROFILE_SCHEMA}")
    jobs = profile.get("required_jobs", [])
    if (not isinstance(jobs, list)
            or not all(isinstance(j, str) and j.strip() for j in jobs)):
        raise GateInputError("required_jobs must be a list of job names")
    children = _normalize_children(profile.get("child_pipelines", []))
    if "required_child_pipelines" in profile:
        children = _normalize_children(profile["required_child_pipelines"])
    jobs = [j.strip() for j in jobs]
    if not jobs and not children:
        raise GateInputError(
            "required-check profile must declare at least one required "
            "job or child pipeline; an empty profile cannot confirm "
            "a strict passed")
    return {"schema": PROFILE_SCHEMA,
            "source": profile.get("source") or "inline",
            "required_jobs": jobs,
            "child_pipelines": children}


def _normalize_children(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise GateInputError("required_child_pipelines must be a list")
    children: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, str):
            entry = {"name": entry}
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("name"), str)
                or not entry["name"].strip()):
            raise GateInputError(
                "required child entries need a non-empty name")
        cjobs = entry.get("required_jobs", [])
        if (not isinstance(cjobs, list)
                or not all(isinstance(j, str) and j.strip()
                           for j in cjobs)):
            raise GateInputError(
                f"required_jobs for child {entry.get('name')!r} "
                "must be a list of job names")
        children.append({"name": entry["name"].strip(),
                         "required_jobs": [j.strip() for j in cjobs]})
    return children


def load_profile(path: Path, *, expected_digest: str | None = None) -> dict[str, Any]:
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise GateInputError(
            f"cannot read required-check profile {path}: {error}") from error
    if expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest:
        raise GateInputError("required-check profile digest mismatch")
    return parse_profile(raw, path)


def parse_profile(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise GateInputError(
            f"required-check profile {path} is not valid JSON: "
            f"{error}") from error
    if isinstance(payload, dict) and "schema" not in payload:
        payload = {**payload, "schema": PROFILE_SCHEMA}
    normalized = normalize_profile(payload)
    normalized["source"] = str(path)
    return normalized


def _wrap(get: Callable[[str, str], Any], host: str, path: str) -> Any:
    try:
        return get(host, path)
    except GateInputError:
        raise
    except Exception as error:
        raise GitlabUnavailable(str(error)[:300]) from error


def _pipeline_id(entry: dict[str, Any]) -> int | None:
    """Usable numeric pipeline id, or None for malformed payloads."""
    value = entry.get("id")
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _collection(get: Callable[[str, str], Any], host: str, path: str,
                first_limit: int) -> list:
    first = _wrap(get, host, path)
    if not isinstance(first, list):
        raise GitlabUnavailable("collection unavailable")
    if len(first) < first_limit:
        return first
    base = path.split("?")[0]
    items = []
    seen = set()
    for page in range(1, 101):
        rows = _wrap(get, host, f"{base}?per_page=100&page={page}")
        if not isinstance(rows, list) or len(rows) > 100:
            raise GitlabUnavailable("invalid collection page")
        signature = json.dumps(rows, sort_keys=True)
        if rows and signature in seen:
            raise GitlabUnavailable("repeated collection page")
        seen.add(signature)
        items.extend(rows)
        if len(rows) < 100:
            return items
    raise GitlabUnavailable("collection page limit reached")


def _head(mr: Any) -> str:
    sha = mr.get("sha") if isinstance(mr, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        raise GitlabUnavailable("merge request head unavailable")
    return sha.lower()


def _newest_by_name(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    newest: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not isinstance(job, dict) or not job.get("name"):
            continue
        prev = newest.get(str(job["name"]))
        try:
            cur_id = int(job.get("id", -1))
            prev_id = int(prev.get("id", -1)) if prev else -1
        except (TypeError, ValueError):
            continue
        if prev is None or cur_id > prev_id:
            newest[str(job["name"])] = job
    return newest


def _check_job_state(state: str) -> str:
    s = (state or "").lower()
    if s in SUCCESS:
        return "success"
    if s in FAILURES:
        return "failed"
    if s in PENDING:
        return "pending"
    if s in CANCELED:
        return "canceled"
    if s in SKIPPED:
        return "skipped"
    if s in MANUAL:
        return "policy_blocked"
    return "unavailable"


def observe(mr_url: str, profile: dict[str, Any] | None,
            get: Callable[[str, str], Any], expected_sha: str | None = None,
            review_read: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any]:
    """Observe the current head SHA pipeline once; never waits, never mutates."""
    ident = parse_mr_url(mr_url)
    host = ident["host"]
    proj = ident["project_encoded"]
    canonical = canonical_url(mr_url)
    required = normalize_profile(profile)
    try:
        mr = _wrap(get, host, f"/projects/{proj}/merge_requests/{ident['iid']}")
        sha = _head(mr)
        if expected_sha and sha != expected_sha.lower():
            return _receipt(canonical, sha, None, None, "mismatch", "sha_mismatch",
                            "the MR head does not equal the expected SHA", required, [], None, None, project=proj)
        pipelines = _collection(
            get, host, f"/projects/{proj}/merge_requests/{ident['iid']}/pipelines", 20)
        if not isinstance(pipelines, list):
            raise GitlabUnavailable("pipeline list unavailable")
        same = [p for p in pipelines
                if isinstance(p, dict)
                and str(p.get("sha", "")).lower() == sha]
        if not same:
            review = review_read(mr) if review_read else None
            if review_read:
                check = _wrap(get, host, f"/projects/{proj}/merge_requests/{ident['iid']}")
                if _head(check) != sha:
                    return _receipt(canonical, sha, None, None, "changed_head", "head_sha_changed",
                                    "the MR head moved during the observation; prior evidence is invalidated",
                                    required, [], None, None,
                                    new_sha=str(check.get("sha", "")) if isinstance(check, dict) else None, project=proj)
            receipt = _receipt(canonical, sha, None, None, "pending",
                            "no_pipeline_for_sha",
                            "no pipeline exists for the current SHA yet",
                            required, [], None, None, project=proj)
            if review_read:
                receipt["review"] = review(mr, check, sha)
            return receipt
        usable = [p for p in same if _pipeline_id(p) is not None]
        if not usable:
            raise GitlabUnavailable(
                "pipeline list for this SHA carries no usable id")
        root = max(usable, key=lambda p: int(p["id"]))
        pid = root.get("id")
        detail = _wrap(get, host, f"/projects/{proj}/pipelines/{pid}")
        jobs_raw = _collection(
            get, host, f"/projects/{proj}/pipelines/{pid}/jobs?per_page=100", 100)
        bridges_raw = _collection(
            get, host, f"/projects/{proj}/pipelines/{pid}/bridges?per_page=100", 100)
        if not isinstance(jobs_raw, list) or not isinstance(bridges_raw, list):
            raise GitlabUnavailable("job or bridge list unavailable")
        newest = _newest_by_name([j for j in jobs_raw
                                  if isinstance(j, dict)])
        required_checks: list[dict[str, Any]] = []
        missing: list[str] = []
        failed: list[dict[str, Any]] = []
        outcome = "passed"
        for name in required["required_jobs"]:
            job = newest.get(name)
            if job is None:
                missing.append(name)
                required_checks.append({"name": name, "status": "missing"})
                continue
            state = _check_job_state(str(job.get("status")))
            required_checks.append({"name": name, "status": state,
                                    "job_id": job.get("id"),
                                    "url": job.get("web_url")})
            if state == "failed":
                failed.append({"name": name, "id": job.get("id"),
                               "url": job.get("web_url"),
                               "project": proj})
            elif state == "pending":
                if outcome == "passed":
                    outcome = "pending"
            elif state != "success":
                if outcome in ("passed", "pending"):
                    outcome = state
        for child in required["child_pipelines"]:
            cname = child["name"]
            bridge = next((b for b in bridges_raw
                           if isinstance(b, dict) and b.get("name") == cname),
                          None)
            downstream = (bridge or {}).get("downstream_pipeline") or {}
            child_id = downstream.get("id")
            if bridge is None or child_id is None:
                bridge_state = _check_job_state(str(bridge.get("status"))) if bridge else None
                if bridge_state in ("failed", "canceled", "skipped", "policy_blocked", "unavailable"):
                    required_checks.append({"name": f"child:{cname}", "status": bridge_state})
                    if bridge_state == "failed":
                        failed.append({"name": f"child:{cname}", "id": None,
                                       "url": bridge.get("web_url"), "project": proj})
                    if outcome in ("passed", "pending"):
                        outcome = bridge_state
                    continue
                if isinstance(detail, dict) and _check_job_state(str(detail.get("status"))) == "pending":
                    required_checks.append({"name": f"child:{cname}", "status": "pending"})
                    if outcome == "passed":
                        outcome = "pending"
                    continue
                missing.append(f"child:{cname}")
                required_checks.append({"name": f"child:{cname}",
                                        "status": "missing"})
                continue
            cproj = downstream.get("project_id", proj)
            cdetail = _wrap(get, host, f"/projects/{cproj}/pipelines/{child_id}")
            if (not isinstance(cdetail, dict)
                    or str(cdetail.get("sha", "")).lower() != sha):
                missing.append(f"child:{cname}")
                required_checks.append({"name": f"child:{cname}",
                                        "status": "missing",
                                        "note": "child pipeline "
                                                "does not prove this SHA"})
                continue
            cjobs_raw = _collection(
                get, host,
                f"/projects/{cproj}/pipelines/{child_id}/jobs?per_page=100", 100)
            if not isinstance(cjobs_raw, list):
                raise GitlabUnavailable("child job list unavailable")
            cnewest = _newest_by_name([j for j in cjobs_raw
                                       if isinstance(j, dict)])
            if not child["required_jobs"]:
                cstate = _check_job_state(str(cdetail.get("status")))
                required_checks.append({"name": f"child:{cname}",
                                        "status": cstate,
                                        "pipeline_id": child_id})
                if cstate == "failed":
                    # Pipeline-level failure: child_id is a pipeline id,
                    # not a job id, so no job is pinned and the probe
                    # issues no trace read for it.
                    failed.append({"name": f"child:{cname}",
                                   "id": None, "project": cproj})
                elif cstate == "pending" and outcome == "passed":
                    outcome = "pending"
                elif cstate not in ("success", "pending") and outcome in (
                        "passed", "pending"):
                    outcome = cstate
                continue
            for cj in child["required_jobs"]:
                job = cnewest.get(cj)
                label = f"child:{cname}/{cj}"
                if job is None:
                    missing.append(label)
                    required_checks.append({"name": label,
                                            "status": "missing"})
                    continue
                state = _check_job_state(str(job.get("status")))
                required_checks.append({"name": label, "status": state,
                                        "job_id": job.get("id"),
                                        "url": job.get("web_url")})
                if state == "failed":
                    failed.append({"name": label, "id": job.get("id"),
                                   "url": job.get("web_url"),
                                   "project": cproj})
                elif state == "pending" and outcome == "passed":
                    outcome = "pending"
                elif state != "success" and outcome in ("passed", "pending"):
                    outcome = state
        if failed:
            outcome = "failed"
        elif missing:
            outcome = "missing_required_check"
        pipeline_url = (detail.get("web_url")
                        if isinstance(detail, dict) else None)
        review = review_read(mr) if review_read else None
        check = _wrap(
            get, host, f"/projects/{proj}/merge_requests/{ident['iid']}")
        if _head(check) != sha:
            new_sha = str(check.get("sha", "")) if isinstance(
                check, dict) else ""
            return _receipt(canonical, sha, pid, pipeline_url,
                            "changed_head", "head_sha_changed",
                            "the MR head moved during the observation; "
                            "prior evidence is invalidated",
                            required, required_checks, None,
                            None, new_sha=new_sha or None, project=proj)
        failed_job = failed[0] if failed else None
        if outcome == "passed":
            reason = "gate_passed"
            error = None
        elif outcome == "failed":
            reason = "required_check_failed"
            error = "a required check failed"
        elif outcome == "missing_required_check":
            reason = "required_check_missing"
            error = ("a declared required check is absent on a terminal "
                     "parent; a green parent alone is never passed")
        elif outcome == "pending":
            reason = "checks_pending"
            error = "checks are still running"
        else:
            reason = f"required_check_{outcome}"
            error = f"a required check is {outcome}"
        receipt = _receipt(canonical, sha, pid, pipeline_url, outcome, reason,
                           error, required, required_checks, failed_job,
                           missing or [], project=proj)
        if review_read:
            receipt["review"] = review(mr, check, sha)
        return receipt
    except GitlabUnavailable as error:
        return {"schema": "pipeline-observer-gate/1", "read_only": True,
                "mr_url": canonical, "sha": None, "pipeline_id": None,
                "pipeline_url": None, "outcome": "unavailable",
                "reason": "gitlab_unavailable", "project": proj,
                "error": str(error)[:300], "required_checks": [],
                "missing_required_checks": [],
                "failed_job": None}


def _receipt(mr_url: str, sha: str | None, pid: Any, purl: Any,
             outcome: str, reason: str, error: str | None,
             required: dict[str, Any],
             checks: list[dict[str, Any]],
             failed_job: dict[str, Any] | None,
             missing: list[str] | None,
             new_sha: str | None = None,
             project: Any = None) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "schema": "pipeline-observer-gate/1", "read_only": True,
        "mr_url": mr_url, "sha": sha, "pipeline_id": pid,
        "pipeline_url": purl, "outcome": outcome, "reason": reason,
        "project": project,
        "required_checks": checks,
        "missing_required_checks": list(missing or []),
        "failed_job": failed_job,
    }
    if error is not None:
        receipt["error"] = error
    if new_sha is not None:
        receipt["new_sha"] = new_sha
        receipt["invalidated"] = True
    return receipt
