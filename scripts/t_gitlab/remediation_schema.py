"""Offline validation of pinned remediation decisions and narrow write guards."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from pipeline_observer.gate import GateInputError, parse_profile
from .models import EXIT_INVALID, TGitlabError, parse_mr_url, validate_sha
from .remediation_read import MAX_ACTIONS

DIGEST = re.compile(r"[0-9a-f]{64}\Z")
DISCUSSION = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def invalid(message: str) -> None:
    raise TGitlabError("invalid_remediation", message, exit_code=EXIT_INVALID)


def profile_params(args: Any) -> dict[str, Any]:
    out = {"url": parse_mr_url(args.url or "")["url"],
           "expected_sha": validate_sha(args.expected_sha or ""), "plan": bool(args.plan)}
    if not args.profile_file:
        invalid("A pinned --profile-file is required for remediation")
    path = Path(args.profile_file).resolve()
    try:
        raw = path.read_bytes()
        parse_profile(raw, path)
    except (OSError, GateInputError) as error:
        raise TGitlabError("invalid_remediation_profile", "Cannot verify the required-check profile", exit_code=EXIT_INVALID) from error
    digest = hashlib.sha256(raw).hexdigest()
    if args.profile_sha256 and args.profile_sha256 != digest:
        invalid("Required-check profile bytes changed")
    return {**out, "profile_file": str(path), "profile_sha256": digest}


def validate_decisions(value: Any, url: str, sha: str) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != {"schema", "mr_url", "expected_sha", "discussions", "jobs"}
            or value.get("schema") != "t-gitlab-remediation/1"
            or value.get("mr_url") != url or value.get("expected_sha") != sha):
        invalid("Decision schema, URL or expected SHA does not match the request")
    discussions, jobs = value["discussions"], value["jobs"]
    if not isinstance(discussions, list) or not isinstance(jobs, list) or len(discussions) + len(jobs) > MAX_ACTIONS:
        invalid(f"Select at most {MAX_ACTIONS} remediation actions")
    seen = set()
    for disc in discussions:
        if (not isinstance(disc, dict) or set(disc) != {"id", "sha256", "addressed"}
                or not isinstance(disc.get("id"), str) or not DISCUSSION.fullmatch(disc["id"])
                or not isinstance(disc.get("sha256"), str) or not DIGEST.fullmatch(disc["sha256"])
                or disc.get("addressed") is not True or disc["id"] in seen):
            invalid("Every selected discussion requires a unique ID, current digest and addressed=true")
        seen.add(disc["id"])
    seen = set()
    for job in jobs:
        if (not isinstance(job, dict) or set(job) != {"id", "pipeline_id", "safe_to_retry"}
                or any(type(job.get(key)) is not int or job[key] < 1 for key in ("id", "pipeline_id"))
                or job.get("safe_to_retry") is not True or job["id"] in seen):
            invalid("Every selected job requires a unique ID, pipeline ID and safe_to_retry=true")
        seen.add(job["id"])
    return value


def remediation_params(command: str, args: Any) -> dict[str, Any]:
    out = profile_params(args)
    if command == "remediation-overview":
        return out
    path_arg = getattr(args, "decisions_file", None)
    if not path_arg:
        invalid("--decisions-file is required; inspect remediation-overview first")
    path = Path(path_arg).resolve()
    try:
        raw = path.read_bytes()
        if len(raw) > 65536:
            invalid("Decision file exceeds 64 KiB")
        value = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TGitlabError("invalid_remediation", "Cannot read decision JSON", exit_code=EXIT_INVALID) from error
    decisions = validate_decisions(value, out["url"], out["expected_sha"])
    digest = hashlib.sha256(raw).hexdigest()
    wanted = getattr(args, "decisions_sha256", None)
    if wanted and wanted != digest:
        invalid("Decision file bytes changed")
    return {**out, "decisions": decisions, "decisions_file": str(path), "decisions_sha256": digest}


def guarded_params(command: str, args: Any) -> dict[str, Any]:
    required = bool(getattr(args, "require_approval", False))
    values = {key: getattr(args, key, None) for key in (
        "expected_sha", "discussion_sha256", "expected_pipeline_id", "safe_to_retry",
    )}
    if not required:
        if any(values.values()):
            invalid("Remediation write guards require --require-approval")
        return {}
    result = {"require_approval": True, "expected_sha": validate_sha(values["expected_sha"] or "")}
    if command == "resolve":
        digest = values["discussion_sha256"]
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest) or args.unresolve:
            invalid("Guarded resolve requires --discussion-sha256 and cannot unresolve")
        result["discussion_sha256"] = digest
    else:
        pid = values["expected_pipeline_id"]
        if not args.url or type(pid) is not int or pid < 1 or not values["safe_to_retry"]:
            invalid("Guarded retry requires an MR, --expected-pipeline-id and --safe-to-retry")
        result.update(expected_pipeline_id=pid, safe_to_retry=True)
    return result
