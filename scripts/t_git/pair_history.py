"""Read-only history evidence for a pinned source/destination pair."""

from __future__ import annotations


def history_assessment(git, source, destination):
    """Classify ancestry separately from exact net-change equivalence.

    Equal base trees plus equal tip trees prove the same net patch, even
    when commits differ. This deliberately does not use a whitespace-insensitive
    patch ID or infer a common base. It cannot authorize rewriting history.
    Missing objects or unreadable history must be handled by the caller.
    """
    new, old = source["head_sha"], destination["head_sha"]
    source_base, destination_base = source["target_sha"], destination["target_sha"]
    source_anchored = git.ancestor(source_base, new)
    destination_anchored = git.ancestor(destination_base, old)
    evidence = {"source_base_ancestor": source_anchored,
                "destination_base_ancestor": destination_anchored,
                "patch_equivalence": "not-needed"}
    if old == new:
        return "equal", evidence
    if git.ancestor(old, new):
        return "fast-forward", evidence
    if git.ancestor(new, old):
        return "reverse-fast-forward", evidence
    evidence["patch_equivalence"] = "unavailable"
    if not source_anchored or not destination_anchored:
        return "diverged", evidence
    source_base_tree = git.tree(source_base)
    destination_base_tree = (source_base_tree if source_base == destination_base
                             else git.tree(destination_base))
    evidence.update(source_base_tree=source_base_tree,
                    destination_base_tree=destination_base_tree)
    if source_base_tree != destination_base_tree:
        # Ancestry is known; exact patch equivalence across unlike bases is not.
        return "diverged", evidence
    source_tree, destination_tree = git.tree(new), git.tree(old)
    same_patch = source_tree == destination_tree
    evidence.update(source_head_tree=source_tree, destination_head_tree=destination_tree,
                    patch_equivalence="proven" if same_patch else "not-equivalent")
    return ("patch-equivalent" if same_patch else "diverged"), evidence
