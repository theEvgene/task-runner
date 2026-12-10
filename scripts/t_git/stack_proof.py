"""Independently verify prepared stack parent, delta and selected squash proofs."""

from __future__ import annotations

from .pair_contract import PairError


def _require(condition, code, ref=None):
    if not condition:
        raise PairError(code, ref=ref)


def _replay(git, old_chain, new_chain, old_base, new_base, rows, ref):
    _require(isinstance(rows, list) and len(rows) == len(old_chain) == len(new_chain),
             "stack_artifact_replay_count", ref)
    for old, new, row in zip(old_chain, new_chain, rows):
        expected = git.delta_digest(old_base, old)
        observed = git.delta_digest(new_base, new)
        _require(isinstance(row, dict) and row.get("old_sha") == old and row.get("new_sha") == new
                 and row.get("parent_sha") == new_base and row.get("delta_sha256") == expected == observed,
                 "stack_artifact_delta_mismatch", ref)
        old_base, new_base = old, new


def verify_prepared(manifest, request, git):
    """Use actual commit objects, not just manifest claims or equal tip trees."""
    rewrite = request["rewrite"]
    _require(manifest["source_repo"] == request["repo"] and manifest["base"] == request["base"]
             and manifest["source_branches"] == request["branches"]
             and manifest["rewrite_kind"] == rewrite["kind"], "stack_artifact_request_mismatch")
    squash = rewrite["kind"] == "squash"
    _require(squash or rewrite["kind"] == "rebase", "stack_artifact_rewrite_unknown")
    selected = set([rewrite["ref"], *rewrite.get("descendants", [])] if squash else rewrite["refs"])
    nodes = {node["ref"]: node for node in request["branches"]}
    heads = {request["base"]["ref"]: request["base"]["sha"]}
    heads.update({ref: node["head_sha"] for ref, node in nodes.items()})
    updates = manifest["updates"]
    _require(len(updates) == len(selected) and {row["ref"] for row in updates} == selected
             and selected <= set(nodes), "stack_artifact_selection_mismatch")
    visited = set()
    for update in updates:
        ref = update["ref"]
        node = nodes[ref]
        parent = node["parent_ref"]
        _require(parent not in selected or parent in visited, "stack_artifact_dependency_order", ref)
        root_squash = squash and ref == rewrite["ref"]
        old_base, new_base = node["parent_sha"], node["parent_sha"] if root_squash else heads[parent]
        old, new = node["head_sha"], update["new_sha"]
        _require(update["expected_old_sha"] == old and update["old_base_sha"] == old_base
                 and update["new_base_sha"] == new_base and update["parent_ref"] == parent
                 and update["prepared_ref"] == ref, "stack_artifact_parent_mismatch", ref)
        old_tree, new_tree = git.commit(old)["tree"], git.commit(new)["tree"]
        _require(update["tree_before"] == old_tree and update["tree_after"] == new_tree
                 and update["tree_unchanged"] is (old_tree == new_tree) and update["changed"] is (old != new),
                 "stack_artifact_tree_mismatch", ref)
        old_chain, new_chain = git.linear(old_base, old), git.linear(new_base, new)
        proof = update["proof"]
        if root_squash:
            commits = rewrite["commits"]
            _require(isinstance(commits, list) and bool(commits) and commits[0] in old_chain,
                     "stack_artifact_squash_selection", ref)
            offset = old_chain.index(commits[0])
            end = offset + len(commits)
            _require(old_chain[offset:end] == commits and proof["squashed_commits"] == commits
                     and new_chain[:offset] == old_chain[:offset] and len(new_chain) > offset,
                     "stack_artifact_squash_selection", ref)
            parent_sha = old_chain[offset - 1] if offset else old_base
            squash_sha = new_chain[offset]
            squashed = git.commit(squash_sha)
            _require(rewrite["parent_sha"] == proof["squash_parent_sha"] == parent_sha
                     and proof["squash_sha"] == squash_sha and squashed["parents"] == [parent_sha]
                     and proof["squash_tree_sha"] == squashed["tree"] == git.commit(commits[-1])["tree"]
                     and squashed["message"] == rewrite["message"].encode("utf-8") and old_tree == new_tree,
                     "stack_artifact_squash_proof", ref)
            _replay(git, old_chain[end:], new_chain[offset + 1:], commits[-1], squash_sha, proof["replayed"], ref)
        else:
            _replay(git, old_chain, new_chain, old_base, new_base, proof["replayed"], ref)
        visited.add(ref)
        heads[ref] = new
