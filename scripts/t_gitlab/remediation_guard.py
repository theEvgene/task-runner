"""Fresh, narrowly scoped guards for opt-in remediation writes on Lenovo."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .core_merge import _approval_assessment
from .models import EXIT_BLOCKED, EXIT_UNKNOWN_MUTATION, TGitlabError, parse_mr_url


def refuse(code: str, message: str, **details: Any) -> None:
    raise TGitlabError(code, message, exit_code=EXIT_BLOCKED,
                       details={"mutation_attempted": False, **details})


def discussion_digest(discussion: Any) -> str:
    """Bind the reviewed contents and note identities; resolution changes no content."""
    if not isinstance(discussion, dict) or not isinstance(discussion.get("id"), str):
        refuse("discussion_unreadable", "Discussion identity is unavailable")
    notes = discussion.get("notes")
    if not isinstance(notes, list) or not notes:
        refuse("discussion_unreadable", "Complete discussion notes are required")
    selected, seen = [], set()
    for note in notes:
        if (not isinstance(note, dict) or type(note.get("id")) is not int
                or note["id"] < 1 or note["id"] in seen
                or not isinstance(note.get("body"), str)
                or type(note.get("resolvable")) is not bool):
            refuse("discussion_unreadable", "A note identity, body or resolvability is unavailable")
        seen.add(note["id"])
        selected.append({key: note.get(key) for key in (
            "id", "body", "author", "system", "position", "resolvable",
        )})
    value = {"id": discussion["id"], "notes": sorted(selected, key=lambda note: note["id"])}
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def current_approval(client: Any, url: str, expected: str) -> dict[str, Any]:
    ident = parse_mr_url(url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    path = f"/projects/{project}/merge_requests/{iid}"
    before = client.get(host, path)
    if not isinstance(before, dict) or before.get("sha") != expected or before.get("state") != "opened":
        refuse("remediation_head_changed", "Expected an open MR at the approved SHA",
               expected_sha=expected, observed_sha=(before or {}).get("sha") if isinstance(before, dict) else None)
    evidence, blockers = _approval_assessment(client, host, project, iid, expected_sha=expected)
    if blockers or not evidence.get("approvers"):
        refuse("remediation_approval_required", "Current required approvals and at least one approval are required",
               blockers=blockers, expected_sha=expected)
    after = client.get(host, path)
    if not isinstance(after, dict) or after.get("sha") != expected or after.get("state") != "opened":
        refuse("remediation_head_changed", "MR moved while approval evidence was read", expected_sha=expected)
    return evidence


def guard_resolve(client: Any, url: str, expected: str, discussion_id: str, digest: str) -> None:
    current_approval(client, url, expected)
    ident = parse_mr_url(url)
    path = f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}/discussions/{discussion_id}"
    disc = client.get(ident["host"], path)
    if not isinstance(disc, dict) or disc.get("id") != discussion_id or discussion_digest(disc) != digest:
        refuse("discussion_changed", "The reviewed discussion has changed", discussion_id=discussion_id)
    relevant = [note for note in disc["notes"] if note["resolvable"]]
    if not relevant or any(type(note.get("resolved")) is not bool for note in relevant):
        refuse("discussion_not_resolvable", "No complete resolvable discussion state", discussion_id=discussion_id)
    # Keep the head check adjacent to the write after loading the thread.
    mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
    if not isinstance(mr, dict) or mr.get("sha") != expected or mr.get("state") != "opened":
        refuse("remediation_head_changed", "MR moved before discussion resolution", expected_sha=expected)


def guard_retry(client: Any, url: str, expected: str, job: dict[str, Any], pipeline_id: int) -> None:
    current_approval(client, url, expected)
    if (str((job.get("commit") or {}).get("id") or "").lower() != expected
            or (job.get("pipeline") or {}).get("id") != pipeline_id):
        refuse("remediation_job_changed", "Retry decision belongs to another SHA or pipeline", job_id=job.get("id"))
    # safe_to_retry is an explicit, exact-job decision. Never infer it from a
    # stage/name or an approval; reject known manual/deployment jobs anyway.
    if job.get("when") == "manual" or job.get("environment") is not None:
        refuse("remediation_retry_unsafe", "Manual/deployment jobs are outside automatic remediation", job_id=job.get("id"))


def verify_resolve_readback(client: Any, url: str, expected: str, disc: Any, digest: str) -> None:
    """Recovery verifies the original content and SHA without writing or approving."""
    ident = parse_mr_url(url)
    mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
    try:
        observed = discussion_digest(disc)
    except TGitlabError as error:
        raise uncertain_write(error, "resolve") from error
    if (observed != digest or not isinstance(mr, dict)
            or mr.get("sha") != expected or mr.get("state") != "opened"):
        raise TGitlabError("remediation_resolve_readback_changed", "Discussion or MR changed; resolution cannot be verified",
                           exit_code=EXIT_UNKNOWN_MUTATION, details={"mutation_attempted": True})


def resolution_matches(client: Any, params: dict[str, Any]) -> bool:
    ident = parse_mr_url(params["url"])
    path = f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}/discussions/{params['discussion_id']}"
    disc = client.get(ident["host"], path)
    if params.get("require_approval"):
        verify_resolve_readback(client, ident["url"], params["expected_sha"], disc, params["discussion_sha256"])
    notes = [note for note in ((disc or {}).get("notes") or []) if isinstance(note, dict) and bool(note.get("resolvable"))]
    return bool(notes) and all(note.get("resolved") is bool(params.get("resolved", True)) for note in notes)


def submit_retry(client: Any, host: str, path: str, guarded: bool) -> Any:
    try:
        return client.post(host, path, {})
    except TGitlabError as error:
        if guarded:
            raise uncertain_write(error, "job-retry") from error
        raise


def uncertain_write(error: TGitlabError, command: str) -> TGitlabError:
    return TGitlabError("remediation_write_unconfirmed", "The guarded write requires same-ID readback",
                       exit_code=EXIT_UNKNOWN_MUTATION,
                       details={"mutation_attempted": True, "command": command, "cause": error.code})
