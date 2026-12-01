#!/usr/bin/env python3
"""Lenovo side: remote steps of the staged task-bundle publication.

Branch-only transport: after the bundle import the driver verifies the
push destination, runs the branch preflight (exact remote target ref),
pushes the exact commit with a SHA-verified readback, and stops. MR
create/update/undraft and MR reconciliation now run through ``t-gitlab``
on Lenovo (``create-mr``/``set-draft``/``overview`` via the signed
transport); Dell prepares history and MR contents. The retired
``gitlab-mr-flow`` freshness preflight, MR publish, and MR observe paths
fail closed with ``retired-use-t-gitlab``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from dell_lan_common import DETAIL_MAX, Stop, git_ok, run


def require(request: dict, action: str) -> None:
    if action not in request["authorized"]:
        raise Stop("consent-missing", code=2, detail=(
            "the user has not authorized the Lenovo action for this run; "
            "ask once for that action and submit a new request that lists it"))


def preflight(request: dict, worktree: Path, flow_dir: Path | None, result: dict) -> None:
    raise Stop("retired-use-t-gitlab", detail=(
        "mr_preflight via gitlab-mr-flow is retired; branch preflight uses "
        "branch_preflight and MR steps run through t-gitlab")[:DETAIL_MAX])


def branch_preflight(request: dict, worktree: Path, result: dict) -> None:
    """Read the exact Git target ref; never inspect merge requests."""
    target = request["targetBranch"]
    observed = remote_head(worktree, target)
    result["preflight"] = {"targetSha": observed}
    if observed != request["expectedBaseSha"]:
        raise Stop("base-mismatch", detail="remote target differs from selected base")


def verify_push_destination(request: dict, worktree: Path) -> None:
    """Bind the actual push URL to the requested host and project without logging it."""
    for flags in (("--all",), ("--push", "--all")):
        ok, urls = git_ok(worktree, "remote", "get-url", *flags, "origin")
        lines = urls.splitlines() if ok else []
        if len(lines) != 1:
            raise Stop("destination-unverified", detail="origin must have one fetch and push URL")
        url = lines[0].strip()
        parsed = urlsplit(url)
        if parsed.scheme in ("https", "http", "ssh"):
            host, path = parsed.hostname, parsed.path.lstrip("/")
        else:
            match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", url)
            host, path = (match.group(1), match.group(2)) if match else (None, "")
        path = path.removesuffix(".git").strip("/")
        if not host or host.lower() != request["host"].lower() or path != request["project"]:
            raise Stop("destination-unverified", detail="origin URL does not match the requested destination")


def push(request: dict, worktree: Path, result: dict) -> str:
    require(request, "push")
    branch = request["branch"]
    remote = request.get("expectedRemoteSha")
    if remote:
        if request.get("state") != "branch":
            raise Stop("request-malformed", detail="remote lease requires branch state")
        ok, _ = git_ok(worktree, "merge-base", "--is-ancestor", remote, request["expectedCommit"])
        if not ok:
            raise Stop("remote-not-ancestor", detail="expected remote SHA is not an ancestor of selected commit")
    if request.get("state") == "branch":
        args = ["-c", "push.pushOption=", "push", "--no-follow-tags", "--recurse-submodules=no",
                *([f"--force-with-lease=refs/heads/{branch}:{remote}"] if remote else []),
                "origin", f"{request['expectedCommit']}:refs/heads/{branch}"]
    else:
        args = ["push", "origin", branch]
    proc = run(["git", "-C", str(worktree), *args])
    observed = remote_head(worktree, branch)
    result["push"] = {"remote": "origin", "branch": branch,
                      "localSha": request["expectedCommit"], "observedRemoteSha": observed,
                      "exitCode": proc.returncode}
    if proc.returncode != 0:
        raise Stop("push-unknown", verdict="unknown", code=3,
                   detail=(proc.stderr or proc.stdout).strip()[:DETAIL_MAX])
    if observed != request["expectedCommit"]:
        raise Stop("push-unknown", verdict="unknown", code=3,
                   detail=f"remote head {observed} is not the task commit after a zero exit")
    return observed


def remote_head(worktree: Path, branch: str) -> str | None:
    ok, output = git_ok(worktree, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if not ok:
        return None
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0].lower()
    return None


def publish(request: dict, worktree: Path, flow_dir: Path | None = None, result: dict | None = None) -> dict:
    raise Stop("retired-use-t-gitlab", verdict="refused", code=1, detail=(
        "combined MR publish is retired: push the branch via the branch-only "
        "route, then run t-gitlab create-mr/set-draft via the signed transport")[:DETAIL_MAX])


def observe(request: dict, worktree: Path, flow_dir: Path | None = None, result: dict | None = None) -> dict | None:
    raise Stop("retired-use-t-gitlab", verdict="refused", code=1, detail=(
        "MR observe via gitlab-mr-flow is retired: reconcile the branch with "
        "--reconcile and inspect MR state via t-gitlab overview")[:DETAIL_MAX])
