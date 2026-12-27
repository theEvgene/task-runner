"""Strict SHA + required-check-profile pipeline verdict through t-gitlab.

Reuses the independent ``pipeline_observer/gate.py`` read (current-SHA gate
plus child-pipeline classification) with the t-gitlab transport
(``GitLabClient`` over Lenovo ``dp glab api``). No legacy gitlab-mr-flow
client, no --client-dir, no flow-dir. Read-only: GET reads only.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .gitlab_client import GitLabClient
from .overview_readiness import parse_approvers, readiness, summarize_discussion_threads
from .devplatform import corporate_approvals, read_approvals
from .models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, TGitlabError, parse_mr_url, validate_sha

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from pipeline_observer.gate import (  # type: ignore[import-not-found]
        GateInputError,
        canonical_url,
        load_profile,
        observe,
    )
    from pipeline_observer.probe import classify_trace  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - defensive
    raise


def _read_log(client: GitLabClient, host: str, project: str, job_id: Any) -> str | None:
    try:
        return client.get_text(host, f"/projects/{project}/jobs/{int(job_id)}/trace")
    except Exception:
        return None


def pipeline_verify(
    client: GitLabClient,
    *,
    mr_url: str,
    expected_sha: str,
    profile_file: str | None = None,
    profile_sha256: str | None = None,
    profile: dict[str, Any] | None = None,
    plan_only: bool = False,
    include_diagnosis: bool = True,
) -> tuple[dict[str, Any], int]:
    want = validate_sha(expected_sha or "")
    canonical = parse_mr_url(mr_url or "")["url"]
    if profile is None:
        if not profile_file:
            raise TGitlabError(
                "missing_profile",
                "--profile-file with pipeline-observer-checks/1 JSON is required",
                exit_code=EXIT_INVALID,
            )
        try:
            profile = load_profile(Path(profile_file), expected_digest=profile_sha256)
        except GateInputError as exc:
            raise TGitlabError("invalid_profile", str(exc)[:300], exit_code=EXIT_INVALID) from exc
    if plan_only:
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "pipeline-verify",
            "mr_url": canonical,
            "expected_sha": want,
            "endpoint": "GET /projects/:id/merge_requests/:iid + pipelines/jobs/bridges",
        }, EXIT_OK
    ident = parse_mr_url(canonical)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]

    def read_review(mr):
        prefix = f"/projects/{project}/merge_requests/{iid}"
        def safe_get(suffix):
            try:
                return client.get(host, prefix + suffix)
            except Exception:
                return None
        approval_error = None
        try:
            approvals = read_approvals(client, host, project, iid, str(mr.get("sha") or "").lower())
        except TGitlabError as exc:
            approvals = None
            approval_error = exc.code
        except Exception:
            # Approval evidence is optional to the strict SHA/CI verdict.
            # Keep failures unknown; never substitute an empty approval list.
            approvals = None
            approval_error = "approval_read_unavailable"
        rules = safe_get("/approval_state")
        if isinstance(rules, dict) and isinstance(rules.get("rules"), list) and any(
            isinstance(rule, dict) and type(rule.get("approvals_required")) is int
            and rule["approvals_required"] < 0 for rule in rules["rules"]
        ):
            rules = None
        names, valid = parse_approvers(approvals)
        try:
            paged = client.paginate(host, prefix + "/discussions")
            if any(not isinstance(d, dict) or not isinstance(d.get("notes"), list)
                   or any(not isinstance(n, dict) for n in d["notes"]) for d in paged["items"]):
                raise ValueError("malformed discussion notes")
            discussions, _, _ = summarize_discussion_threads(paged["items"], paged["completeness"])
        except Exception:
            discussions = {"status": "unknown", "complete": False, "unresolved_count": None}
        def finish(initial, final, sha):
            approval, mergeability = readiness(initial, final, sha, sha, names, valid, rules)
            if corporate_approvals(host):
                approval["source"] = "devplatform"
                approval["request_id"] = (approvals or {}).get("request_id")
                if approval_error:
                    approval["reason"] = approval_error
            if approval_error:
                approval["read_error"] = approval_error
            return {"approval_evidence": approval, "discussions": discussions, "mergeability": mergeability}
        return finish

    def read_page(host, path):
        rows, headers = client.get_page(host, path)
        return rows, GitLabClient._has_next_page(headers)

    try:
        status = observe(canonical, profile, client.get, expected_sha=want, review_read=read_review,
                         read_page=read_page if hasattr(client, "get_page") else None)
    except GateInputError as exc:
        raise TGitlabError("invalid_profile", str(exc)[:300], exit_code=EXIT_INVALID) from exc
    except Exception as exc:
        raise TGitlabError("gitlab_unavailable", str(exc)[:300], exit_code=EXIT_BLOCKED) from exc
    observed = status.get("new_sha") if status.get("outcome") == "changed_head" else status.get("sha")
    base: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "command": "pipeline-verify",
        "mr_url": canonical,
        "expected_sha": want,
        "observed_sha": observed,
        "status_outcome": status.get("outcome"),
        "status": status,
        "pipeline_id": status.get("pipeline_id"),
        "pipeline_url": status.get("pipeline_url"),
    }
    review = status.get("review") or {"approval_evidence": None, "discussions": {"status": "unknown", "unresolved_count": None}, "mergeability": None}
    base.update(review)
    outcome = status.get("outcome")
    if not isinstance(observed, str):
        base["verdict"] = outcome if isinstance(outcome, str) else "unavailable"
        base["reason"] = status.get("reason") or f"status_{base['verdict']}"
        for key in ("missing_required_checks", "error"):
            if status.get(key) is not None:
                base[key] = status.get(key)
        return base, EXIT_BLOCKED
    if observed.lower() != want:
        base.update(
            verdict="mismatch",
            reason="sha_mismatch",
            error="the MR head does not equal the expected SHA; prior pipeline evidence is invalidated",
        )
        return base, EXIT_BLOCKED
    if outcome == "passed":
        base.update(ok=True, verdict="passed", reason="gate_passed")
        return base, EXIT_OK
    base["verdict"] = outcome if isinstance(outcome, str) else "unavailable"
    base["reason"] = status.get("reason") or f"status_{base['verdict']}"
    for key in ("failed_job", "missing_required_checks", "error"):
        if status.get(key) is not None:
            base[key] = status.get(key)
    failed = status.get("failed_job") or {}
    if include_diagnosis and isinstance(failed, dict) and failed.get("id") is not None:
        project = failed.get("project") or status.get("project")
        trace = None
        try:
            if project is not None:
                host = canonical.split("/")[2]
                trace = _read_log(client, host, str(project), failed.get("id"))
        except Exception:
            trace = None
        signature = classify_trace(trace if isinstance(trace, str) else None, str(failed.get("name", "")))
        base["diagnosis"] = {
            "log_available": signature["log_available"],
            "cause": signature["kind"],
            "test": signature["test"],
            "error": signature["error"],
            "built_in_repeats": signature["built_in_repeats"],
            "decision": "stop",
            "decision_reason": "log_unavailable" if not signature["log_available"] else "diagnose_first",
        }
    return base, EXIT_BLOCKED
