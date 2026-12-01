"""Structured Lenovo result envelopes consumed by Dell readback."""

from __future__ import annotations

import json
import os
import re

from dell_standalone_common import (
    PUBLISH_EXISTING_RESULT_SCHEMA, TRANSFER_RESULT_SCHEMA,
)
from description_proof import description_proof
from publish_receipt_gate import is_published as _gate_published

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
PUBLISH_RESULT_SCHEMA = "dell-lan-publish-result/1"
GITLAB_READBACK = "t-gitlab MR readback (create-mr/overview) + SHA-verified branch push"
PUBLISH_DRIVER = "scripts/dell_lan/lenovo_publish.py"
TRANSFER_DRIVER = "scripts/dell_lan/lenovo_transfer.py"
PUBLISH_EXISTING_DRIVER = "scripts/dell_lan/lenovo_publish_existing.py"
DRIVER_SCHEMAS = {
    PUBLISH_RESULT_SCHEMA: PUBLISH_DRIVER,
    TRANSFER_RESULT_SCHEMA: TRANSFER_DRIVER,
    PUBLISH_EXISTING_RESULT_SCHEMA: PUBLISH_EXISTING_DRIVER,
}
PUBLICATION_DRIVER_SCHEMAS = {PUBLISH_RESULT_SCHEMA, PUBLISH_EXISTING_RESULT_SCHEMA}
DETAIL_MAX = 400


def normalise_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(value.strip()))


class Stop(Exception):
    """A fail-closed stop with a reason, a verdict and an exit code."""

    def __init__(self, reason: str, verdict: str = "mismatch", code: int = 1,
                 detail: str = "", queue: dict | None = None,
                 publication: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.verdict = verdict
        self.code = code
        self.detail = detail
        self.queue = queue
        self.publication = publication


def unwrap_driver(document: dict, args, queue: dict) -> tuple[dict | None, dict]:
    """Validate a driver envelope before its nested identity receipt."""

    outcome = document.get("outcome")
    if outcome == "unknown":
        raise Stop("outcome-unknown", verdict="unknown", code=3, queue=queue,
                   detail=json.dumps({
                       "stage": document.get("stage"),
                       "reason": (document.get("error") or {}).get("reason"),
                   })[:DETAIL_MAX])
    if outcome not in ("ok", "observed"):
        raise Stop("publication-job-failed", verdict="rejected", queue=queue,
                   detail=f"driver outcome {outcome}")
    if outcome == "ok" and not _gate_published(document, args.task_commit):
        if document.get("stage") != "readback":
            raise Stop("publication-readback-malformed", queue=queue,
                       detail=f"ok at {document.get('stage')}")
    identity = document.get("identity")
    if identity is None:
        push = document.get("push") if isinstance(document.get("push"), dict) else {}
        observed = str(push.get("observedRemoteSha") or "").lower()
        if observed and observed == str(args.task_commit).lower():
            return None, document
        raise Stop("publication-absent", queue=queue, detail=(
            "the Lenovo observation found no branch push proof for this commit; "
            "verify the branch via the branch-only route and MR state via t-gitlab"))
    push = document.get("push") if isinstance(document.get("push"), dict) else {}
    observed = str(push.get("observedRemoteSha") or "").lower()
    if observed and observed != args.task_commit:
        raise Stop("publication-push-mismatch", queue=queue,
                   detail=f"{observed} != {args.task_commit}")
    mr = document.get("mr") if isinstance(document.get("mr"), dict) else {}
    if mr.get("created") is not False and not description_proof(mr)["descriptionVerified"]:
        raise Stop("publication-readback-malformed", queue=queue, detail=(
            "driver carries no exact signed-description proof"))
    if isinstance(identity, dict):
        if mr.get("url") and mr["url"] != identity.get("mr_url"):
            raise Stop("publication-readback-malformed", queue=queue,
                       detail="driver MR URL differs from the identity receipt")
        if mr.get("iid") is not None and mr["iid"] != identity.get("iid"):
            raise Stop("publication-readback-malformed", queue=queue,
                       detail="driver MR IID differs from the identity receipt")
    return identity, document


def blank_publication(provenance: str) -> dict:
    return {
        "readbackObserved": False, "bound": False,
        "provenance": provenance, "source": GITLAB_READBACK,
        "driver": None, "driverStage": None, "driverOutcome": None,
        "authorized": None, "pushObservedSha": None, "mrCreated": None,
        "descriptionVerified": False,
        "descriptionExpectedSha256": None,
        "descriptionObservedSha256": None,
        "gitlabHost": None, "projectPath": None, "iid": None,
        "mrUrl": None, "state": None, "sourceBranch": None,
        "targetBranch": None, "headSha": None, "targetSha": None,
        "capturedAt": None, "localChecked": False,
        "declaredSimulated": None, "simulated": None,
        "capturedHours": None,
    }


def blank_transfer() -> dict:
    return {
        "readbackObserved": False, "bound": False, "driver": None,
        "driverStage": None, "driverOutcome": None, "authorized": None,
        "branch": None, "commit": None, "worktree": None,
        "clean": None, "matches": None,
    }


def unwrap_transfer(document: dict, args, queue: dict) -> dict:
    """Bind a sealed standalone transfer result to its requested identity."""

    outcome = document.get("outcome")
    if outcome == "unknown":
        raise Stop("outcome-unknown", verdict="unknown", code=3, queue=queue,
                   detail=json.dumps({
                       "stage": document.get("stage"),
                       "reason": (document.get("error") or {}).get("reason"),
                   })[:DETAIL_MAX])
    if outcome not in ("ok", "observed"):
        raise Stop("publication-job-failed", verdict="rejected", queue=queue,
                   detail=f"transfer driver outcome {outcome}")
    imported = document.get("import")
    if not isinstance(imported, dict):
        raise Stop("publication-readback-malformed", queue=queue,
                   detail="transfer result has no import observation")
    branch = str(imported.get("branch") or "")
    commit = str(imported.get("commit") or "").lower()
    worktree = str(imported.get("worktree") or "")
    clean = imported.get("clean") is True
    matches = imported.get("matches") is True
    if document.get("push") is not None or document.get("mr") is not None:
        raise Stop("publication-readback-malformed", queue=queue,
                   detail="transfer result unexpectedly contains publication state")
    if not branch or not worktree or not SHA_RE.match(commit):
        raise Stop("publication-readback-malformed", queue=queue,
                   detail="transfer branch/commit/worktree fields are missing")
    if commit != args.task_commit:
        raise Stop("publication-head-mismatch", queue=queue,
                   detail=f"{commit} != {args.task_commit}")
    if args.source_branch and branch != args.source_branch:
        raise Stop("publication-branch-mismatch", queue=queue, detail=branch[:DETAIL_MAX])
    expected_worktree = getattr(args, "lenovo_worktree", None)
    if not expected_worktree:
        raise Stop("transfer-worktree-unpinned", queue=queue,
                   detail="standalone transfer readback requires --lenovo-worktree")
    if normalise_path(worktree) != normalise_path(str(expected_worktree)):
        raise Stop("transfer-worktree-mismatch", queue=queue, detail=json.dumps({
            "expected": str(expected_worktree), "observed": worktree,
        })[:DETAIL_MAX])
    if not clean or not matches:
        raise Stop("outcome-unknown", verdict="unknown", code=3, queue=queue,
                   detail="transfer did not prove a clean matching branch worktree")
    return {
        "readbackObserved": True, "bound": True, "driver": TRANSFER_DRIVER,
        "driverStage": document.get("stage"), "driverOutcome": outcome,
        "authorized": document.get("authorized"), "branch": branch,
        "commit": commit, "worktree": worktree, "clean": clean,
        "matches": matches,
    }


NEXT_ACTION = {
    "clean": "transfer for Lenovo publication when authorized",
    "head-unreadable": "repair repository access and re-read HEAD; transfer nothing",
    "base-mismatch": "re-anchor the copy to the published base SHA and re-verify",
    "git-failed": "repair repository access and re-read the working tree state",
    "worktree-unregistered": "recreate the task worktree from the anchored base and re-verify",
    "worktree-head-mismatch": "re-cut the task commit in the task worktree and re-verify",
    "transfer-worktree-unpinned": "repeat readback with the requested Lenovo worktree path; trust no unpinned transfer result",
    "transfer-worktree-mismatch": "reconcile the signed transfer request and returned Lenovo worktree before any retry",
    "bundle-manifest-malformed": "re-stage the bundle and manifest with this repository's scripts/dell_lan/stage_bundle.py (docs/dell-lan.md step 4); no external stager is accepted",
    "bundle-path-refused": "rebuild the manifest with contained relative paths and re-verify",
    "bundle-missing": "re-stage the bundle from the intact origin and re-verify",
    "bundle-mismatch": "re-stage the bundle from the intact origin and re-verify",
    "bundle-unreadable": "re-stage the bundle from the intact origin and re-verify",
    "bundle-tip-mismatch": "re-stage the bundle from the task worktree tip and re-verify",
    "key-refused": "fix the key location or content outside the checkout, the queue, and the shared folder, then re-verify",
    "queue-job-missing": "keep the slot, reconcile the job id with the Lenovo owner; a result is never trusted without its job",
    "queue-job-unverifiable": "keep the slot, reconcile the job id with the Lenovo owner; a result is never trusted without its job",
    "queue-job-mismatch": "re-submit the documented branch-only readback as a new job id",
    "queue-result-unverifiable": "keep the slot, ask the Lenovo owner for the sealed result of this job id, never trust a hand-edited file",
    "queue-result-unreadable": "keep the slot, re-fetch the sealed result of this job id with the bridge",
    "publication-job-failed": "read the carried exit code and stderr, fix on the anchored base, then a new job id",
    "publication-readback-malformed": "reconcile the signed request and description proof; do not start a second writer",
    "publication-head-mismatch": "reconcile: the observed MR head is not the task commit; do not claim publication",
    "publication-push-mismatch": "reconcile: the remote branch head is not the task commit; do not claim publication",
    "publication-absent": "nothing is published: with per-action consent submit a publish request, or stop",
    "publication-local-head-mismatch": "reconcile: the Lenovo checkout does not carry the task commit; re-transfer and re-read",
    "publication-project-mismatch": "reconcile: the observed project is not the expected project",
    "publication-branch-mismatch": "reconcile: the observed branch is not the expected branch",
    "publication-fields-missing": "reconcile the signed request and description proof; do not start a second writer",
    "outcome-unknown": "keep the slot occupied, re-fetch the same job id, do not start a second writer",
    "artifact-stale": "re-sync and re-read before transfer; offline work stays on the anchored base",
    "published": "published readback recorded; keep the receipt as the publication evidence",
    "transferred": "verified transfer recorded; publish this exact branch and SHA only when authorized",
    "simulated": "fixture chain recorded; this is never live publication evidence",
    "ready": "transfer for Lenovo publication when authorized",
}
