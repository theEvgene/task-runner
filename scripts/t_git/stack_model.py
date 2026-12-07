"""Explicit, pinned stack relationships and read-only rewrite validation."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT
from .stack_git import MAX_COMMITS, Git, fail, sha

CONFIG_SCHEMA = "t-git-stack-config/1"
RESULT_SCHEMA = "t-git-stack/1"


def canonical(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _ref(value: Any, git: Git) -> str:
    if not isinstance(value, str) or not value.startswith("refs/heads/"):
        fail("stack-invalid-ref", "Stack entries require full local branch refs.")
    if git.run("check-ref-format", value, allowed=(0, 1))[0]:
        fail("stack-invalid-ref", "A stack branch ref is invalid.")
    return value


def _shape(value: Any, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or set(value) - required - optional or required - set(value):
        fail("stack-invalid-config", "Stack configuration has missing or unknown fields.")
    return value


def load(config: dict[str, Any]) -> tuple[dict[str, Any], Git, list[dict[str, Any]]]:
    """Validate declared identities; never infer dependencies from branch names."""
    _shape(config, {"schema", "repo", "base", "branches"}, {"rewrite"})
    if config["schema"] != CONFIG_SCHEMA or not isinstance(config["repo"], str):
        fail("stack-invalid-config", "Expected a stack config with a local repository.")
    candidate = Path(config["repo"])
    if not candidate.is_absolute() or not candidate.is_dir():
        fail("stack-invalid-repo", "repo must name an existing absolute local directory.")
    repo = candidate.resolve()
    git = Git(repo)
    bare = git.text("rev-parse", "--is-bare-repository") == "true"
    actual = Path(git.text("rev-parse", "--absolute-git-dir") if bare else
                  git.text("rev-parse", "--show-toplevel")).resolve()
    if actual != repo:
        fail("stack-repo-root-required", "repo must name the repository root.")
    if git.text("rev-parse", "--is-shallow-repository") != "false":
        fail("stack-shallow-repo", "Stack ancestry requires complete local history.",
             exit_code=EXIT_BLOCKED)
    normalized = copy.deepcopy(config)
    normalized["repo"] = str(repo)
    base = _shape(normalized["base"], {"ref", "sha"})
    base["ref"] = _ref(base["ref"], git)
    base["sha"] = sha(base["sha"], "base.sha")
    entries = normalized["branches"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
        fail("stack-invalid-branches", "A stack requires 1–64 explicit branches.")
    nodes = {}
    for node in entries:
        _shape(node, {"ref", "head_sha", "parent_ref", "parent_sha"})
        node["ref"] = _ref(node["ref"], git)
        node["parent_ref"] = _ref(node["parent_ref"], git)
        sha(node["head_sha"], "head_sha")
        sha(node["parent_sha"], "parent_sha")
        if node["ref"] in nodes or node["ref"] == base["ref"]:
            fail("stack-duplicate-ref", "Stack branch refs must be unique.")
        nodes[node["ref"]] = node
    for node in entries:
        if node["parent_ref"] != base["ref"] and node["parent_ref"] not in nodes:
            fail("stack-parent-missing", "A declared stack parent is absent.",
                 ref=node["ref"], parent_ref=node["parent_ref"])
    ordered, active, seen = [], set(), set()

    def visit(ref: str) -> None:
        if ref in active:
            fail("stack-cycle", "Stack relationships contain a cycle.",
                 exit_code=EXIT_CONFLICT, ref=ref)
        if ref in seen or ref == base["ref"]:
            return
        active.add(ref)
        visit(nodes[ref]["parent_ref"])
        active.remove(ref)
        seen.add(ref)
        ordered.append(nodes[ref])

    for node in entries:
        visit(node["ref"])
    verify_pins(normalized, git)
    for node in ordered:
        git.commit(node["parent_sha"])
        code = git.run("merge-base", "--is-ancestor", node["parent_sha"],
                       node["head_sha"], allowed=(0, 1))[0]
        if code:
            fail("stack-anchor-not-ancestor", "Recorded parent is not an ancestor of its child.",
                 exit_code=EXIT_CONFLICT, ref=node["ref"], parent_sha=node["parent_sha"],
                 head_sha=node["head_sha"])
    return normalized, git, ordered


def verify_pins(config: dict[str, Any], git: Git) -> None:
    pairs = [(config["base"]["ref"], config["base"]["sha"])]
    pairs += [(node["ref"], node["head_sha"]) for node in config["branches"]]
    for ref, expected in pairs:
        observed = git.head(ref)
        if observed != expected:
            fail("stack-head-drift", "A pinned local branch changed.", exit_code=EXIT_CONFLICT,
                 ref=ref, expected_sha=expected, observed_sha=observed)


def clean(git: Git) -> bool:
    if git.text("rev-parse", "--is-bare-repository") == "true":
        return True
    # Even `git status` may execute a configured clean/process filter while
    # hashing a worktree file. Refuse before status, including local includes;
    # disabling a filter and declaring its unfiltered bytes clean is unsound.
    external = git.run("config", "--includes", "--name-only", "--get-regexp",
                       r"^filter\..*\.(clean|smudge|process)$", allowed=(0, 1))[1]
    if external:
        fail("stack-external-filter", "Worktree cleanliness needs an external Git filter.",
             exit_code=EXIT_BLOCKED)
    entries = git.run("ls-files", "--stage", "-z")[1].split(b"\0")
    if any(entry.startswith(b"160000 ") for entry in entries):
        fail("stack-submodule-worktree", "Submodule worktree cleanliness needs a separate safe verifier.",
             exit_code=EXIT_BLOCKED)
    return not git.run("status", "--porcelain=v1", "-z", "--untracked-files=all")[1]


def inspect(config: dict[str, Any]) -> dict[str, Any]:
    config, git, ordered = load(config)
    heads = {config["base"]["ref"]: config["base"]["sha"]}
    heads.update({node["ref"]: node["head_sha"] for node in ordered})
    rows, needs_rebase = [], set()
    for node in ordered:
        stale = node["parent_sha"] != heads[node["parent_ref"]]
        inherited = node["parent_ref"] in needs_rebase
        if stale or inherited:
            needs_rebase.add(node["ref"])
        rows.append({**node, "current_parent_sha": heads[node["parent_ref"]],
                     "stale": stale, "stale_parent_dependency": inherited,
                     "needs_rebase": stale or inherited})
    verify_pins(config, git)
    return {"schema": RESULT_SCHEMA, "ok": True, "command": "stack-inspect",
            "repo": config["repo"], "base": config["base"], "branches": rows,
            "stale_refs": [node["ref"] for node in rows if node["stale"]],
            "needs_rebase_refs": [node["ref"] for node in rows if node["needs_rebase"]],
            "worktree_clean": clean(git), "read_only": True,
            "published": False, "next_actions": []}


def selection(config: dict[str, Any], git: Git,
              ordered: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    rewrite = config.get("rewrite")
    if not isinstance(rewrite, dict) or rewrite.get("kind") not in ("rebase", "squash"):
        fail("stack-rewrite-required", "Choose an explicit rebase or squash intent.")
    if rewrite["kind"] == "rebase":
        _shape(rewrite, {"kind", "refs"})
        refs = rewrite["refs"]
    else:
        _shape(rewrite, {"kind", "ref", "commits", "parent_sha", "message"}, {"descendants"})
        descendants = rewrite.get("descendants", [])
        if not isinstance(descendants, list):
            fail("stack-invalid-selection", "Squash descendants must be a list of refs.")
        refs = [rewrite["ref"], *descendants]
        message = rewrite["message"]
        if not isinstance(message, str) or not message.strip() or "\0" in message or len(message.encode("utf-8")) > 65536:
            fail("stack-invalid-message", "Squash needs a nonempty UTF-8 message of at most 64 KiB.")
        sha(rewrite["parent_sha"], "rewrite.parent_sha")
    if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) for ref in refs):
        fail("stack-invalid-selection", "Choose explicit branch refs.")
    nodes = {node["ref"]: node for node in ordered}
    if len(set(refs)) != len(refs) or set(refs) - set(nodes):
        fail("stack-invalid-selection", "Selected branch refs must be unique known entries.")
    if rewrite["kind"] == "squash":
        chain = git.linear(nodes[rewrite["ref"]]["parent_sha"], nodes[rewrite["ref"]]["head_sha"])
        commits = rewrite["commits"]
        if not isinstance(commits, list) or len(commits) < 2 or any(not isinstance(oid, str) for oid in commits):
            fail("stack-invalid-selection", "Squash requires at least two consecutive commits.")
        if commits[0] not in chain:
            fail("stack-selection-outside-range", "Squash selection is outside the anchored branch.")
        start = chain.index(commits[0])
        if chain[start:start + len(commits)] != commits:
            fail("stack-nonconsecutive-selection", "Squash preserves only consecutive, ordered selections.",
                 exit_code=EXIT_CONFLICT)
        parent = git.commit(commits[0])["parents"]
        if parent != [rewrite["parent_sha"]]:
            fail("stack-parent-drift", "Selected range has a different parent.",
                 exit_code=EXIT_CONFLICT, expected_sha=rewrite["parent_sha"], observed_parents=parent)
        for ref in refs[1:]:
            parent_ref = nodes[ref]["parent_ref"]
            while parent_ref in nodes and parent_ref != rewrite["ref"]:
                if parent_ref not in refs:
                    fail("stack-selection-gap", "Selected descendants must include their rewritten parents.")
                parent_ref = nodes[parent_ref]["parent_ref"]
            if parent_ref != rewrite["ref"]:
                fail("stack-unrelated-descendant", "Squash descendants must depend on its selected branch.")
    total = 0
    for node in ordered:
        if node["ref"] in refs:
            total += len(git.linear(node["parent_sha"], node["head_sha"]))
    if total > MAX_COMMITS:
        fail("stack-range-limit", "Selected stack exceeds the total rewrite limit.",
             exit_code=EXIT_BLOCKED, max_commits=MAX_COMMITS)
    return rewrite, [node["ref"] for node in ordered if node["ref"] in refs]


def plan(config: dict[str, Any]) -> dict[str, Any]:
    config, git, ordered = load(config)
    rewrite, refs = selection(config, git, ordered)
    if not clean(git):
        fail("stack-dirty-worktree", "Prepare requires a clean source worktree.",
             exit_code=EXIT_CONFLICT)
    affected = set(refs)
    for node in ordered:
        if node["parent_ref"] in affected:
            affected.add(node["ref"])
    verify_pins(config, git)
    return {"schema": RESULT_SCHEMA, "ok": True, "command": "stack-prepare",
            "planned": True, "read_only": True, "published": False,
            "request_sha256": digest(config), "rewrite_kind": rewrite["kind"],
            "selection": rewrite,
            "rewrite_refs": refs,
            "unselected_descendants": [node["ref"] for node in ordered
                                       if node["ref"] in affected - set(refs)],
            "leases": [{"ref": node["ref"], "expected_old_sha": node["head_sha"]}
                       for node in ordered if node["ref"] in refs],
            "next_actions": []}
