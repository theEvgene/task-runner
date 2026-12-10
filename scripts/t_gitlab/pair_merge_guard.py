"""Opt-in paired merge pre-submit guard; ordinary merge-mr is unchanged."""

from __future__ import annotations

import re

from .core_merge import assess_merge
from .models import EXIT_BLOCKED, EXIT_INVALID, TGitlabError, parse_mr_url
from .pair_state import EvidenceError, observe, snapshot_digest


def pair_guard(client, params):
    pin = params.get("pair_state_sha256")
    if pin is None:
        return None
    if (not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin)
            or not params.get("profile_file") or not params.get("profile_sha256")):
        raise TGitlabError("pair_merge_pin_invalid", "Paired merge requires a snapshot digest and strict profile",
                           exit_code=EXIT_INVALID)
    url, expected = params["url"], params["expected_sha"]

    def guard():
        mr, blockers, evidence = assess_merge(
            client, mr_url=url, expected_sha=expected,
            profile_file=params["profile_file"], profile_sha256=params["profile_sha256"])
        codes = sorted({item["code"] for item in blockers})
        if blockers or not evidence["approvals"].get("approvers"):
            raise TGitlabError("pair_merge_gates_changed", "Paired merge readiness no longer verified",
                               exit_code=EXIT_BLOCKED, details={"mr_url": url, "expected_sha": expected,
                               "blockers": codes, "mutation_attempted": False})
        try:
            snapshot = observe(client, parse_mr_url(url))
        except EvidenceError as error:
            raise TGitlabError("pair_merge_snapshot_unavailable", "Cannot prove paired snapshot",
                               exit_code=EXIT_BLOCKED, details={"mr_url": url, "mutation_attempted": False}) from error
        if (snapshot["state"] != "open" or snapshot["head_sha"] != expected
                or snapshot_digest(snapshot) != pin):
            raise TGitlabError("pair_merge_snapshot_changed", "Paired MR or refs changed before submission",
                               exit_code=EXIT_BLOCKED, details={"mr_url": url, "expected_sha": expected,
                               "observed_sha": snapshot["head_sha"], "mutation_attempted": False})
    return guard
