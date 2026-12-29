"""Isolated local Git rewrite planner for the mirror-pr workflow.

The planner works only in a fresh scratch repository and never reads or moves
source refs or worktrees. It proves the PR's change set relative to its old
base survives rebase/squash onto the fresh mirrored base byte-for-byte.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import mirror_pr_checks as checks
from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_INVALID, TGitError
from .stack_git import Git
from .stack_prepare import _replay

SHA_FIELDS = ("old_base_sha", "new_base_sha", "old_head_sha")


def _require_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 40 \
            or any(char not in "0123456789abcdef" for char in value):
        raise TGitError("mirror-pr-sha-invalid", f"{field} requires an exact 40-hex SHA",
                        exit_code=EXIT_INVALID, details={"field": field})
    return value


def _changed_paths(git: Git, base: str, head: str) -> list[str]:
    _, raw = git.run(
        "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv",
        "--no-color", "--no-renames", "--name-only", "-z", base, head, "--")
    paths: list[str] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        try:
            paths.append(item.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise TGitError(
                "mirror-pr-path-encoding",
                "Changed path is not valid UTF-8; the change set cannot be proven",
                exit_code=EXIT_BLOCKED,
            ) from error
    return sorted(set(paths))


def read_change_set(git: Git, base_sha: str, head_sha: str) -> dict[str, Any]:
    """Read one bounded change-set proof relative to its exact base."""

    base = _require_sha(base_sha, "base_sha")
    head = _require_sha(head_sha, "head_sha")
    for sha, field in ((base, "base_sha"), (head, "head_sha")):
        try:
            git.commit(sha)
        except TGitError as error:
            raise TGitError(
                "mirror-pr-object-unavailable",
                f"{field} is not available as a local commit object",
                exit_code=EXIT_BLOCKED,
                details={"field": field, "sha": sha},
            ) from error
    return {
        "base_sha": base,
        "head_sha": head,
        "paths": _changed_paths(git, base, head),
        "digest": git.delta_digest(base, head),
    }


def _ancestor(git: Git, ancestor: str, descendant: str) -> bool:
    code, _ = git.run("merge-base", "--is-ancestor", ancestor, descendant,
                      allowed=(0, 1))
    return code == 0


def _conflict_paths(git: Git) -> list[str]:
    try:
        _, raw = git.run("diff", "--name-only", "--diff-filter=U", "-z",
                         allowed=(0, 128))
    except TGitError:
        return []
    return sorted({
        item.decode("utf-8", errors="replace")
        for item in raw.split(b"\0") if item
    })


def _translate_replay_error(error: TGitError, git: Git, *, old_base: str,
                            new_base: str, old_head: str) -> TGitError:
    if error.code == "stack-rebase-conflict":
        return TGitError(
            "mirror-pr-rebase-conflict",
            "The PR history conflicts with the fresh mirrored base",
            exit_code=EXIT_CONFLICT,
            hint="Resolve the PR branch against the fresh base before mirroring.",
            details={
                "conflict_files": _conflict_paths(git),
                "old_base_sha": old_base,
                "new_base_sha": new_base,
                "old_head_sha": old_head,
                "replayed_commit": (error.details or {}).get("commit"),
            },
        )
    if error.code == "stack-delta-mismatch":
        return TGitError(
            "mirror-pr-extraneous-change",
            "Replaying the PR changed a commit delta; extraneous content is refused",
            exit_code=EXIT_CONFLICT,
            details={
                "old_base_sha": old_base,
                "new_base_sha": new_base,
                "old_head_sha": old_head,
                **(error.details or {}),
            },
        )
    if error.code in ("stack-nonlinear-range",):
        return TGitError(
            "mirror-pr-history-divergence",
            "The PR history is not a linear descendant of its recorded base",
            exit_code=EXIT_CONFLICT,
            details={
                "old_base_sha": old_base,
                "new_base_sha": new_base,
                "old_head_sha": old_head,
                **(error.details or {}),
            },
        )
    return error


def prepare_rewrite(
    workspace: str | Path,
    source_repo: str | Path,
    *,
    old_base_sha: str,
    new_base_sha: str,
    old_head_sha: str,
    squash: bool = False,
) -> dict[str, Any]:
    """Prepare and prove an isolated rebase/squash in a new scratch repository.

    ``workspace`` must not exist yet and is created exclusively by this call.
    The resulting repository stays at ``workspace`` with detached ``HEAD`` at
    the prepared commit so an owner can publish exactly that object tree.
    """

    old_base = _require_sha(old_base_sha, "old_base_sha")
    new_base = _require_sha(new_base_sha, "new_base_sha")
    old_head = _require_sha(old_head_sha, "old_head_sha")
    if type(squash) is not bool:
        raise TGitError("mirror-pr-invalid-squash", "squash must be boolean",
                        exit_code=EXIT_INVALID)
    source = Path(source_repo)
    if not source.is_dir():
        raise TGitError("mirror-pr-repo-missing", "The source repository is unavailable",
                        exit_code=EXIT_INVALID, details={"repo": str(source)})
    out = Path(workspace)
    if not out.is_absolute():
        raise TGitError("mirror-pr-workspace-invalid",
                        "Scratch workspace must be an absolute new directory",
                        exit_code=EXIT_INVALID)
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise TGitError("mirror-pr-workspace-exists",
                        "Scratch workspace already exists; preparation never reuses it",
                        exit_code=EXIT_CONFLICT) from error
    except OSError as error:
        raise TGitError("mirror-pr-workspace-unavailable",
                        "Scratch workspace could not be created",
                        exit_code=EXIT_BLOCKED) from error

    git = Git(out)
    git.run("init", "--quiet", "--object-format=sha1")
    pins = sorted({old_base, new_base, old_head})
    try:
        git.run("fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--", str(source.resolve()), *pins)
    except TGitError as error:
        raise TGitError(
            "mirror-pr-object-unavailable",
            "Required base or head objects are unavailable locally",
            exit_code=EXIT_BLOCKED,
            details={"field": "pinned_commits", "sha": pins},
        ) from error
    for sha, label in ((old_base, "old_base_sha"), (new_base, "new_base_sha"),
                       (old_head, "old_head_sha")):
        try:
            git.commit(sha)
        except TGitError as error:
            raise TGitError(
                "mirror-pr-object-unavailable",
                f"{label} is not available as a local commit object",
                exit_code=EXIT_BLOCKED,
                details={"field": label, "sha": sha},
            ) from error

    if not _ancestor(git, old_base, old_head):
        raise TGitError(
            "mirror-pr-history-divergence",
            "The PR head is not a descendant of its recorded base",
            exit_code=EXIT_CONFLICT,
            hint="Diagnose PR base and history before mirroring.",
            details={"old_base_sha": old_base, "old_head_sha": old_head},
        )
    if not _ancestor(git, old_base, new_base):
        raise TGitError(
            "mirror-pr-base-divergence",
            "The fresh mirrored base does not descend from the PR base; history diverged",
            exit_code=EXIT_CONFLICT,
            hint="Refresh the canonical base or investigate rewritten master history.",
            details={"old_base_sha": old_base, "new_base_sha": new_base,
                     "old_head_sha": old_head},
        )

    before = read_change_set(git, old_base, old_head)
    try:
        commits = git.linear(old_base, old_head)
    except TGitError as error:
        raise _translate_replay_error(error, git, old_base=old_base,
                                      new_base=new_base, old_head=old_head) from error

    proofs: list[dict[str, Any]] = []
    try:
        if commits:
            replayed, proofs = _replay(git, commits, old_base, new_base, mirror_batch=True)
        else:
            replayed = new_base
    except TGitError as error:
        raise _translate_replay_error(error, git, old_base=old_base,
                                      new_base=new_base, old_head=old_head) from error

    prepared_tree = git.commit(replayed)["tree"]
    if squash and commits:
        template = git.commit(old_head)
        new_head = git.write_commit(template, prepared_tree, new_base)
        if git.commit(new_head)["tree"] != prepared_tree:
            raise TGitError("mirror-pr-squash-tree-mismatch",
                            "Squashed commit tree did not match the replayed tree",
                            exit_code=EXIT_CONFLICT)
    else:
        new_head = replayed

    after = read_change_set(git, new_base, new_head)
    composition = checks.check_change_set_composition(
        before=before, after=after, label="feature-rewrite")
    old_tree = git.commit(old_head)["tree"]
    old_base_tree = git.commit(old_base)["tree"]
    new_tree = git.commit(new_head)["tree"]
    new_base_tree = git.commit(new_base)["tree"]
    equivalence = checks.check_content_equivalence(
        {"head_sha": old_head, "tree_sha": old_tree, "base_sha": old_base,
         "base_tree_sha": old_base_tree, "change_set": before},
        {"head_sha": new_head, "tree_sha": new_tree, "base_sha": new_base,
         "base_tree_sha": new_base_tree, "change_set": after},
    )

    git.run("-c", "advice.detachedHead=false", "checkout", "--detach", new_head)
    code, status = git.run("status", "--porcelain", "-z", allowed=(0,))
    if code != 0 or status:
        raise TGitError("mirror-pr-workspace-dirty",
                        "Prepared scratch worktree is not clean",
                        exit_code=EXIT_CONFLICT)
    return {
        "old_base_sha": old_base,
        "new_base_sha": new_base,
        "old_head_sha": old_head,
        "new_head_sha": new_head,
        "squash": bool(squash),
        "old_tree_sha": old_tree,
        "old_base_tree_sha": old_base_tree,
        "new_tree_sha": new_tree,
        "new_base_tree_sha": new_base_tree,
        "change_set_before": before,
        "change_set_after": after,
        "conflict": False,
        "conflicts": [],
        "replayed_count": len(proofs) if not squash else 0,
        "proofs": proofs,
        "composition": composition,
        "equivalence": equivalence,
        "workspace": str(out.resolve()),
        "prepared": new_head != old_head,
    }
