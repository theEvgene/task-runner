"""Shared pure pair receipt and merge-evidence contracts."""

from __future__ import annotations

import hashlib
import json


class PairError(ValueError):
    def __init__(self, code, exit_code=4, **details):
        super().__init__(code)
        self.code, self.exit_code, self.details = code, exit_code, details


# Only the existing t-gitlab paired guard may prove that a guarded merge was
# never submitted: it runs before the single PUT and reports one of these codes
# with an explicit ``mutation_attempted: false`` under ``error.details``.
PRE_SUBMIT_REFUSALS = frozenset({"pair_merge_gates_changed", "pair_merge_snapshot_changed",
                                 "pair_merge_snapshot_unavailable"})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def prove_merged(snapshot, git):
    """Different squash SHAs are permitted only with real local tree proof."""
    if any(row["state"] != "merged" for row in snapshot.values()):
        return {"verified": False, "reason": "provider_merge_incomplete"}
    if snapshot["github"]["head_sha"] != snapshot["gitlab"]["head_sha"]:
        return {"verified": False, "reason": "original_head_conflict"}
    evidence = {}
    for side, row in snapshot.items():
        if not git.ancestor(row["merge_sha"], row["target_sha"]):
            return {"verified": False, "reason": "merged_commit_not_on_target", "side": side}
        evidence[side] = {"merge_sha": row["merge_sha"], "merge_tree": git.tree(row["merge_sha"]),
                          "target_sha": row["target_sha"], "target_tree": git.tree(row["target_sha"])}
    left, right = evidence["github"], evidence["gitlab"]
    verified = left["merge_tree"] == right["merge_tree"] and left["target_tree"] == right["target_tree"]
    return {"verified": verified, "reason": "merged_trees_equal" if verified else "merged_tree_conflict",
            "evidence": evidence}
