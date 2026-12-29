"""Prepare verified stack rewrites in owned storage; publication is separate."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT
from .stack_git import Git, fail
from .stack_model import RESULT_SCHEMA, canonical, clean, digest, load, plan, selection, verify_pins

ARTIFACT_SCHEMA = "t-git-stack-artifact/1"


def _write(path: Path, payload: dict[str, Any]) -> None:
    with path.open("xb") as stream:
        stream.write(canonical(payload))
        stream.flush()
        os.fsync(stream.fileno())


def _remove_owned(path: Path) -> None:
    """Remove only the directory this invocation created.

    Git writes read-only object files, so a plain rmtree fails on Windows.
    Clear that bit and retry each entry; a still-failing removal propagates.
    """

    def retry(function: Any, name: str, _error: Any) -> None:
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def _replay(git: Git, commits: list[str], old_base: str,
            new_base: str, *, mirror_batch: bool = False) -> tuple[str, list[dict[str, Any]]]:
    """Reparent equal trees, otherwise replay and prove each exact raw delta."""
    equal_base_tree = git.commit(old_base)["tree"] == git.commit(new_base)["tree"]
    parent, proofs = new_base, []
    if not equal_base_tree:
        git.run("-c", "advice.detachedHead=false", "checkout", "--detach", new_base)
    for old in commits:
        source = git.commit(old)
        if equal_base_tree:
            tree = source["tree"]
        else:
            code, _ = git.run("cherry-pick", "--no-commit", old, allowed=(0, 1))
            if code:
                fail("stack-rebase-conflict", "A selected commit could not be replayed.",
                     exit_code=EXIT_CONFLICT, commit=old, new_parent_sha=parent)
            tree = git.text("write-tree")
        new = git.write_commit(source, tree, parent)
        if mirror_batch:
            before, after = git.mirror_delta_pair(source["parents"][0], old, parent, new)
        else:
            before = git.delta_digest(source["parents"][0], old)
            after = git.delta_digest(parent, new)
        if before != after:
            fail("stack-delta-mismatch", "Replay changed a selected commit's delta.",
                 exit_code=EXIT_CONFLICT, old_sha=old, new_sha=new,
                 expected_delta=before, observed_delta=after)
        proofs.append({"old_sha": old, "new_sha": new, "parent_sha": parent,
                       "delta_sha256": after, "signature_removed": source["signed"]})
        parent = new
        if not equal_base_tree:
            # Only the freshly initialized, owned preparation repository is
            # checked out. No source refs, index, config, or worktree is edited.
            git.run("-c", "advice.detachedHead=false", "checkout", "--detach", new)
    return parent, proofs


def _squash(git: Git, node: dict[str, Any], rewrite: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    selected = rewrite["commits"]
    first, last = git.commit(selected[0]), git.commit(selected[-1])
    new = git.write_commit(first, last["tree"], rewrite["parent_sha"],
                           rewrite["message"].encode("utf-8"))
    chain = git.linear(node["parent_sha"], node["head_sha"])
    suffix = chain[chain.index(selected[-1]) + 1:]
    result, replayed = _replay(git, suffix, selected[-1], new)
    if git.commit(result)["tree"] != git.commit(node["head_sha"])["tree"]:
        fail("stack-tree-mismatch", "Squash changed the branch's final tree.",
             exit_code=EXIT_CONFLICT)
    return result, {"squashed_commits": selected, "squash_sha": new,
                    "squash_parent_sha": rewrite["parent_sha"],
                    "squash_tree_sha": last["tree"], "replayed": replayed,
                    "signatures_removed": [oid for oid in selected if git.commit(oid)["signed"]]}


def prepare(config: dict[str, Any], artifact_dir: str | Path) -> dict[str, Any]:
    """The manifest is the atomic completion marker. Partial artifacts never resume.

    A caller resumes a completed preparation using verify_artifact and its
    previously saved digest. Re-running prepare cannot replace any directory.
    """
    config, source, ordered = load(config)
    planned = plan(config)
    rewrite, selected = selection(config, source, ordered)
    output = Path(artifact_dir)
    if not output.is_absolute() or not output.parent.is_dir():
        fail("stack-invalid-artifact-path", "Use a new absolute directory under an existing parent.")
    output = output.parent.resolve() / output.name
    source_root = Path(config["repo"])
    git_dir = Path(source.text("rev-parse", "--absolute-git-dir")).resolve()
    common_path = Path(source.text("rev-parse", "--git-common-dir"))
    common = (common_path if common_path.is_absolute() else source_root / common_path).resolve()
    if any(output == protected or protected in output.parents
           for protected in (source_root, git_dir, common)):
        fail("stack-artifact-inside-source", "Preparation storage must be outside the source repository.")
    try:
        output.mkdir()
    except FileExistsError:
        fail("stack-artifact-exists", "Preparation never reuses or overwrites an existing directory.",
             exit_code=EXIT_CONFLICT)
    completed = False
    try:
        _write(output / "request.json", config)
        repo = output / "repo"
        repo.mkdir()
        staged = Git(repo)
        staged.run("init", "--quiet", "--object-format=sha1")
        pins = sorted({config["base"]["sha"], *[node["head_sha"] for node in ordered]})
        staged.run("fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                   "--", config["repo"], *pins)
        heads = {config["base"]["ref"]: config["base"]["sha"]}
        heads.update({node["ref"]: node["head_sha"] for node in ordered})
        updates = []
        for node in ordered:
            if node["ref"] not in selected:
                continue
            new_base = heads[node["parent_ref"]]
            if rewrite["kind"] == "squash" and node["ref"] == rewrite["ref"]:
                new_base = node["parent_sha"]  # Squash never silently rebases.
                new, proof = _squash(staged, node, rewrite)
            else:
                new, replayed = _replay(staged, staged.linear(node["parent_sha"], node["head_sha"]),
                                        node["parent_sha"], new_base)
                proof = {"replayed": replayed}
            tree_before = staged.commit(node["head_sha"])["tree"]
            tree_after = staged.commit(new)["tree"]
            staged.run("update-ref", node["ref"], new, "0" * 40)
            heads[node["ref"]] = new
            updates.append({"ref": node["ref"], "prepared_ref": node["ref"],
                            "expected_old_sha": node["head_sha"], "new_sha": new,
                            "parent_ref": node["parent_ref"], "old_base_sha": node["parent_sha"],
                            "new_base_sha": new_base, "tree_before": tree_before,
                            "tree_after": tree_after, "tree_unchanged": tree_before == tree_after,
                            "changed": new != node["head_sha"], "proof": proof})
        staged.run("-c", "advice.detachedHead=false", "checkout", "--detach", updates[-1]["new_sha"])
        if not clean(staged):
            fail("stack-artifact-dirty", "The isolated prepared worktree is not clean.",
                 exit_code=EXIT_CONFLICT)
        verify_pins(config, source)
        if not clean(source):
            fail("stack-dirty-worktree", "Source worktree changed during preparation.",
                 exit_code=EXIT_CONFLICT)
        manifest = {"schema": ARTIFACT_SCHEMA, "complete": True,
                    "request_sha256": digest(config), "repo": str(repo),
                    "source_repo": config["repo"], "base": config["base"],
                    "source_branches": config["branches"], "rewrite_kind": rewrite["kind"],
                    "updates": updates, "unselected_descendants": planned["unselected_descendants"],
                    "published": False, "preparation_only": True,
                    "lease_evidence": "local snapshot only; no remote reads performed",
                    "publication_requires": "paired-owner route with fresh remote reads, exact leases and durable same-op recovery"}
        _write(output / "manifest.pending.json", manifest)
        os.replace(output / "manifest.pending.json", output / "manifest.json")
        completed = True
        return {"schema": RESULT_SCHEMA, "ok": True, "command": "stack-prepare",
                "status": "prepared", "published": False, "preparation_only": True,
                "artifact_path": str(output / "manifest.json"),
                "artifact_sha256": digest(manifest), "artifact": manifest, "next_actions": []}
    except OSError as error:
        fail("stack-artifact-write-failed", "Local preparation could not be saved.",
             exit_code=EXIT_BLOCKED, cause=type(error).__name__)
    finally:
        if not completed:
            # output was created exclusively by this invocation, outside source.
            propagating = sys.exc_info()[1]
            try:
                _remove_owned(output)
            except OSError as error:
                if propagating is not None:
                    details = getattr(propagating, "details", None)
                    if isinstance(details, dict):
                        details.setdefault("artifact_dir", str(output))
                        details.setdefault("cleanup_error", type(error).__name__)
                    raise propagating
                fail("stack-artifact-cleanup-failed", "Incomplete preparation storage needs inspection.",
                     exit_code=EXIT_BLOCKED, artifact_dir=str(output), cause=type(error).__name__)


def verify_artifact(path: str | Path, expected_digest: str) -> dict[str, Any]:
    """Read-only verification against the digest saved by the operation owner."""
    location = Path(path)
    if location.is_dir():
        location = location / "manifest.json"
    if not isinstance(expected_digest, str) or len(expected_digest) != 64:
        fail("stack-artifact-digest-required", "Provide the saved artifact SHA-256 digest.")
    try:
        raw = location.read_bytes()
        if len(raw) > 2 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != expected_digest:
            fail("stack-artifact-digest-mismatch", "Preparation manifest differs from the saved digest.",
                 exit_code=EXIT_CONFLICT)
        manifest = json.loads(raw)
        request = json.loads((location.parent / "request.json").read_bytes())
    except (OSError, ValueError, UnicodeError) as error:
        fail("stack-artifact-unavailable", "Complete preparation evidence is unavailable.",
             exit_code=EXIT_BLOCKED, cause=type(error).__name__)
    repo = location.parent.resolve() / "repo"
    if (canonical(manifest) != raw or manifest.get("schema") != ARTIFACT_SCHEMA
            or manifest.get("complete") is not True or manifest.get("published") is not False
            or manifest.get("repo") != str(repo) or digest(request) != manifest.get("request_sha256")):
        fail("stack-artifact-invalid", "Preparation identity or request binding is invalid.",
             exit_code=EXIT_CONFLICT)
    git = Git(repo)
    if not clean(git):
        fail("stack-artifact-dirty", "The prepared worktree was modified after preparation.",
             exit_code=EXIT_CONFLICT)
    for update in manifest["updates"]:
        if git.head(update["prepared_ref"]) != update["new_sha"]:
            fail("stack-artifact-ref-drift", "A prepared branch moved after preparation.",
                 exit_code=EXIT_CONFLICT, ref=update["ref"])
        if git.commit(update["new_sha"])["tree"] != update["tree_after"]:
            fail("stack-artifact-tree-mismatch", "A prepared commit has the wrong tree.",
                 exit_code=EXIT_CONFLICT, ref=update["ref"])
    from .pair_contract import PairError
    from .stack_proof import verify_prepared
    try:
        verify_prepared(manifest, request, git)
    except PairError as error:
        fail(error.code, "Prepared history proof differs from actual Git objects.",
             exit_code=EXIT_CONFLICT, **error.details)
    except (KeyError, TypeError, ValueError):
        fail("stack-artifact-invalid", "Prepared history proof has invalid shape.", exit_code=EXIT_CONFLICT)
    return manifest
