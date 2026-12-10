"""Trusted not-started proof carried by a signed GitLab merge child receipt.

Only the existing t-gitlab paired guard may prove that a guarded merge stopped
before its single PUT. This module keeps that narrow proof outside the pair
adapter so provider IO stays one concern per file.
"""

from __future__ import annotations

from t_gitlab.pair_state import EvidenceError, _sha

from .errors import EXIT_BLOCKED
from .pair_contract import PRE_SUBMIT_REFUSALS


def merge_refusal(result, *, op_id, mr_url, expected_sha):
    """Return the bounded not-started refusal carried by a signed child receipt.

    The owner reports the same operation ID, the exact MR, and an explicit
    boolean ``mutation_attempted: false`` under ``error.details``. Anything
    else - a transport failure, another operation or MR, a different head, a
    missing or non-boolean flag, or an unknown outcome - stays unproven, so the
    caller keeps its reservation and never resubmits.
    """
    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    if result.get("command") != "merge-mr" or result.get("op_id") != op_id:
        return None
    if result.get("exit_code") != EXIT_BLOCKED:
        return None
    error = result.get("error")
    if not isinstance(error, dict) or error.get("code") not in PRE_SUBMIT_REFUSALS:
        return None
    if error.get("hint") is not None and not isinstance(error["hint"], str):
        return None
    details = error.get("details")
    if (not isinstance(details, dict) or details.get("mr_url") != mr_url
            or details.get("mutation_attempted") is not False
            or details.get("expected_sha", expected_sha) != expected_sha):
        return None
    observed = details.get("observed_sha")
    if observed is not None:
        try:
            _sha(observed)
        except EvidenceError:
            return None
    return {"code": error["code"], "reason": error["code"],
            "job_id": result.get("job_id"), "expected_sha": expected_sha,
            "observed_sha": observed, "mutation_attempted": False}
