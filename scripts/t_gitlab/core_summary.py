"""Read-only multi-MR summary built from overview plus the optional strict gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .core_ci import read_overview
from .core_gate import pipeline_verify
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_OK,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
    validate_sha,
)

def _merge_blockers(overview: dict[str, Any]) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(code: str, detail: Any = None) -> None:
        if code in seen:
            return
        seen.add(code)
        blockers.append({"code": code, "detail": detail})

    mr = overview.get("mr") or {}
    if bool(mr.get("draft")):
        add("draft_status")
    mergeability = overview.get("mergeability") or {}
    if mergeability.get("mergeable") is False:
        add("native_merge_blocked", mergeability.get("block_reason"))
    discussions = overview.get("discussions") or {}
    if discussions.get("has_unresolved") is True:
        add("discussions_not_resolved", discussions.get("unresolved_count"))
    for rule in (overview.get("approval_evidence") or {}).get("required_rules") or []:
        if isinstance(rule, dict) and rule.get("satisfied") is False:
            add(f"approval_rule:{rule.get('name')}", rule.get("name"))
    pipeline = overview.get("pipeline")
    if pipeline is None:
        add("ci_absent")
    elif str(pipeline.get("status") or "").lower() != "success":
        add(f"ci_{pipeline.get('status')}", pipeline.get("status"))
    return blockers


def _required_checks(overview: dict[str, Any], gate: dict[str, Any] | None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for rule in (overview.get("approval_evidence") or {}).get("required_rules") or []:
        if isinstance(rule, dict):
            checks.append(
                {"kind": "approval", "name": rule.get("name"), "satisfied": bool(rule.get("satisfied"))}
            )
    if gate is not None:
        for check in (gate.get("status") or {}).get("required_checks") or []:
            if isinstance(check, dict):
                checks.append(
                    {
                        "kind": "ci",
                        "name": check.get("name"),
                        "status": check.get("status"),
                        "satisfied": check.get("status") == "success",
                        "job_id": check.get("job_id"),
                    }
                )
    else:
        pipeline = overview.get("pipeline")
        if isinstance(pipeline, dict):
            checks.append(
                {
                    "kind": "ci",
                    "name": "pipeline",
                    "status": pipeline.get("status"),
                    "satisfied": str(pipeline.get("status") or "").lower() == "success",
                }
            )
    return checks


def summarize_mrs(
    client: GitLabClient,
    *,
    mr_urls: list[str],
    chunk_dir: str | Path | None = None,
    handle_prefix: str | None = None,
    profile_file: str | None = None,
    profile_sha256: str | None = None,
    max_mrs: int = 20,
) -> tuple[dict[str, Any], int]:
    """Summarize independent MRs; one unavailable MR never erases another result."""
    canonical_urls: list[str] = []
    for raw in mr_urls:
        canonical = parse_mr_url(raw)["url"]
        if canonical not in canonical_urls:
            canonical_urls.append(canonical)
    if not canonical_urls:
        raise TGitlabError("missing_url", "Pass at least one --url", exit_code=2)

    results: list[dict[str, Any]] = []
    unavailable = 0
    incomplete = 0
    for index, canonical in enumerate(canonical_urls, start=1):
        try:
            overview, overview_code = read_overview(
                client,
                mr_url=canonical,
                include_advisory=False,
                chunk_dir=chunk_dir,
                handle_prefix=f"{handle_prefix or 'summary'}-{index}",
            )
        except TGitlabError as exc:
            unavailable += 1
            results.append(
                {
                    "mr_url": canonical,
                    "ok": False,
                    "outcome": "unavailable",
                    "head_sha": {"observed": None, "expected": None},
                    "pipeline": None,
                    "approvals": None,
                    "mergeability": None,
                    "merge_blockers": [],
                    "required_checks": [],
                    "failed_jobs": [],
                    "error": exc.to_dict()["error"],
                }
            )
            continue

        try:
            observed = validate_sha(str((overview.get("mr") or {}).get("sha") or ""))
        except TGitlabError as exc:
            unavailable += 1
            results.append(
                {
                    "mr_url": canonical,
                    "ok": False,
                    "outcome": "unavailable",
                    "head_sha": {"observed": None, "expected": None},
                    "pipeline": None,
                    "approvals": None,
                    "mergeability": None,
                    "merge_blockers": [],
                    "required_checks": [],
                    "failed_jobs": [],
                    "error": exc.to_dict()["error"],
                }
            )
            continue
        gate: dict[str, Any] | None = None
        gate_ok = True
        if profile_file:
            try:
                gate, gate_code = pipeline_verify(
                    client,
                    mr_url=canonical,
                    include_diagnosis=False,
                    expected_sha=observed,
                    profile_file=profile_file,
                    profile_sha256=profile_sha256,
                )
                gate_ok = gate_code == EXIT_OK and gate.get("verdict") == "passed"
            except TGitlabError as exc:
                gate = {"verdict": "unavailable", "reason": exc.code}
                gate_ok = False
        result = {
            "mr_url": canonical,
            "ok": overview_code == EXIT_OK and gate_ok,
            "outcome": "summarized" if overview_code == EXIT_OK and gate_ok else "incomplete",
            "head_sha": {"observed": observed, "expected": observed if gate is not None else None},
            "pipeline": overview.get("pipeline"),
            "approvals": overview.get("approval_evidence"),
            "mergeability": overview.get("mergeability"),
            "merge_blockers": _merge_blockers(overview),
            "required_checks": _required_checks(overview, gate),
            "failed_jobs": overview.get("failed_jobs") or [],
            "failed_triggers": overview.get("failed_triggers") or [],
            "discussions": overview.get("discussions"),
            "completeness": overview.get("completeness"),
        }
        if gate is not None:
            result["strict_gate"] = {
                "verdict": gate.get("verdict"),
                "reason": gate.get("reason"),
                "pipeline_id": gate.get("pipeline_id"),
                "pipeline_url": gate.get("pipeline_url"),
                "failed_job": gate.get("failed_job"),
            }
        if overview_code != EXIT_OK or not gate_ok:
            incomplete += 1
        results.append(result)

    summarized = len(results) - unavailable - incomplete
    candidates: list[dict[str, Any]] = []
    first_available = next((item for item in results if item["outcome"] == "summarized"), None)
    if first_available is not None and not first_available["merge_blockers"]:
        head = first_available["head_sha"]["observed"]
        candidates.append(
            {
                "kind": "merge_mr",
                "command": f"t-gitlab merge-mr --url {first_available['mr_url']} --expected-sha {head} --plan",
                "reason": "Plan an explicit GitLab merge at this head SHA",
                "args": {"url": first_available["mr_url"], "expected_sha": head, "plan": True},
            }
        )
    first_problem = next((item for item in results if item["outcome"] != "summarized"), None)
    if first_problem is not None:
        candidates.append(
            {
                "kind": "overview",
                "command": f"t-gitlab overview --url {first_problem['mr_url']}",
                "reason": "Inspect an unavailable or incomplete MR summary",
                "args": {"url": first_problem["mr_url"]},
            }
        )

    if unavailable:
        exit_code = EXIT_BLOCKED
    elif incomplete:
        exit_code = EXIT_INCOMPLETE
    else:
        exit_code = EXIT_OK
    payload = {
        "schema": SCHEMA_VERSION,
        "ok": unavailable == 0 and incomplete == 0,
        "command": "mr-summary",
        "selector": {
            "urls": canonical_urls,
            "count": len(canonical_urls),
            "max_mrs": max_mrs,
            "strict_profile": bool(profile_file),
        },
        "results": results,
        "summary": {
            "total": len(results),
            "summarized": summarized,
            "incomplete": incomplete,
            "unavailable": unavailable,
        },
        "next_actions": build_next_actions(candidates),
    }
    return payload, exit_code
