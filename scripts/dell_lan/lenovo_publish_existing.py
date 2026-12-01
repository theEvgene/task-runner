#!/usr/bin/env python3
"""Lenovo side: push an already existing branch (no bundle, no MR write).

The branch must already exist in the Lenovo checkout at exactly
``expectedCommit``. The driver verifies the branch and worktree heads,
runs the branch preflight against the exact remote target ref, pushes the
exact commit with a SHA-verified readback, and stops. MR create/update
runs separately through ``t-gitlab`` on Lenovo; Dell prepares history
and MR contents.

SHA protection and per-action consent (``push`` for the write,
``reconcile`` for the probe) match the combined driver.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from dell_lan_common import (
    DETAIL_MAX, Stop, git_ok, load_json, sha256_bytes,
)
from dell_standalone_common import (
    PUBLISH_EXISTING_REQUEST_SCHEMA, PUBLISH_EXISTING_RESULT_SCHEMA,
)
from lenovo_remote import push, require, branch_preflight
from lenovo_remote import verify_push_destination as _verify_dest

BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="lenovo_publish_existing.py", description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--reconcile", action="store_true",
                        help="read-only probe: observe the remote branch, never write")
    parser.add_argument("--flow-dir", type=Path, default=None,
                        help="retired: gitlab-mr-flow dir is no longer used")
    return parser.parse_args(argv)


def validated(request_path: Path, expected_digest: str, reconcile: bool) -> dict:
    raw = request_path.read_bytes()
    if sha256_bytes(raw) != (expected_digest or "").lower():
        raise Stop("request-digest-mismatch", detail="request digest mismatch")
    request = load_json(request_path, "request-malformed")
    if request.get("schema") != PUBLISH_EXISTING_REQUEST_SCHEMA:
        raise Stop("request-malformed", detail=f"expected {PUBLISH_EXISTING_REQUEST_SCHEMA}")
    for name in ("branch", "targetBranch"):
        value = str(request.get(name) or "")
        if not value or not BRANCH_RE.match(value) or ".." in value or value.startswith("-"):
            raise Stop("request-malformed", detail=f"{name} is not a safe branch name")
    for name in ("expectedBaseSha", "expectedCommit"):
        value = str(request.get(name) or "").lower()
        if len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
            raise Stop("request-malformed", detail=f"{name} must be 40 hex")
        request[name] = value
    if not request.get("host") or any(c in str(request["host"]) for c in "/\\@"):
        raise Stop("request-malformed", detail="host must be the bare GitLab hostname")
    if not request.get("project") or "/" not in str(request.get("project")):
        raise Stop("request-malformed", detail="project must be group/project")
    authorized = request.get("authorized")
    if not isinstance(authorized, list) or not authorized:
        raise Stop("request-malformed", detail="authorized must be a non-empty list")
    unknown = sorted(set(authorized) - {"import", "push", "mr", "undraft", "reconcile"})
    if unknown:
        raise Stop("request-malformed", detail=f"unknown authorization: {', '.join(unknown)}")
    if "push" not in authorized:
        raise Stop("consent-missing", code=2, detail="publish-existing needs push in authorized")
    if "mr" in authorized or "undraft" in authorized:
        raise Stop("retired-use-t-gitlab", detail=(
            "mr/undraft retired on this route: push the branch, then run "
            "t-gitlab create-mr/set-draft via the signed transport"))
    if request.get("state") != "branch":
        raise Stop("request-malformed", detail=(
            "state must be branch (combined MR publish retired; "
            "use t-gitlab create-mr/set-draft)"))
    for retired in ("changeType", "jiraKey", "subject", "descriptionFile",
                    "descriptionBytes", "descriptionSha256"):
        if request.get(retired) not in (None, ""):
            raise Stop("request-malformed", detail=(
                f"{retired} retired on this route; MR contents travel via t-gitlab"))
    request["reconcileOnly"] = bool(reconcile or request.get("reconcileOnly"))
    return request


def check_existing_branch(request: dict) -> Path:
    checkout = Path(request["lenovoCheckout"])
    worktree = Path(request["lenovoWorktree"])
    expected = request["expectedCommit"]
    ok, _ = git_ok(checkout, "rev-parse", "--verify", f"{request['expectedBaseSha']}^{{commit}}")
    if not ok:
        raise Stop("base-mismatch", detail="Lenovo checkout lacks the expected base commit")
    ok, current = git_ok(checkout, "rev-parse", "--verify", f"refs/heads/{request['branch']}")
    if not ok:
        raise Stop("branch-missing", detail=f"refs/heads/{request['branch']} does not exist")
    if current.lower() != expected:
        raise Stop("artifact-mismatch", detail=f"branch is at {current.lower()} != {expected}")
    if not worktree.is_dir():
        raise Stop("branch-owned", detail=f"{worktree} is not a readable worktree")
    ok, head = git_ok(worktree, "rev-parse", "--verify", "HEAD")
    if not ok or head.lower() != expected:
        raise Stop("artifact-mismatch", detail="task worktree HEAD is not the task commit")
    return worktree


def main(argv=None) -> int:
    args = parse(argv)
    result = {"schema": PUBLISH_EXISTING_RESULT_SCHEMA, "outcome": "refused",
              "stage": "request", "token": None, "authorized": [], "bundle": None,
              "import": None, "preflight": None, "push": None, "mr": None,
              "identity": None, "undraft": None,
              "pipeline": {"waited": False, "polled": False},
              "missing": None, "error": None, "finishedAt": None}
    code = 0
    try:
        if args.flow_dir is not None:
            raise Stop("usage", code=2, detail="--flow-dir is retired; use t-gitlab via the signed transport")
        request = validated(Path(args.request), args.request_sha256, args.reconcile)
        result["token"] = request["token"]
        result["authorized"] = request["authorized"]
        if request["reconcileOnly"]:
            require(request, "reconcile")
            result["stage"] = "reconcile"
            worktree = check_existing_branch(request)
            _verify_dest(request, worktree)
            branch_preflight(request, worktree, result)
            from lenovo_remote import remote_head
            observed = remote_head(worktree, request["branch"])
            result["push"] = {"remote": "origin", "branch": request["branch"],
                              "localSha": request["expectedCommit"],
                              "observedRemoteSha": observed, "exitCode": None}
            if observed != request["expectedCommit"]:
                raise Stop("push-unknown", verdict="unknown", code=3,
                           detail="remote branch is absent, unreadable, or differs")
            result["outcome"] = "observed"
        else:
            result["stage"] = "branch"
            worktree = check_existing_branch(request)
            result["import"] = {"branch": request["branch"], "commit": request["expectedCommit"],
                                "worktree": str(worktree), "reused": True, "existing": True}
            result["stage"] = "preflight"
            _verify_dest(request, worktree)
            branch_preflight(request, worktree, result)
            result["stage"] = "push"
            push(request, worktree, result)
            observed = (result.get("push") or {}).get("observedRemoteSha")
            if str(observed or "").lower() != request["expectedCommit"]:
                raise Stop("push-unknown", verdict="unknown", code=3,
                           detail="remote branch head is not the task commit after push")
            result["stage"] = "readback"
            result["mr"] = {"url": None, "iid": None, "draft": None, "created": False,
                            "note": "retired: create or update the MR via t-gitlab create-mr/set-draft"}
            result["outcome"] = "ok"
    except Stop as stop:
        result["outcome"] = stop.verdict if stop.verdict in ("unknown", "refused") else "refused"
        result["error"] = {"reason": stop.reason, "detail": stop.detail}
        code = stop.code
    except OSError as error:
        result["outcome"] = "unknown"
        result["error"] = {"reason": "io-error", "detail": str(error)[:DETAIL_MAX]}
        code = 3
    except Exception as error:  # noqa: BLE001 - an unattended driver always answers
        result["outcome"] = "unknown"
        result["error"] = {"reason": "driver-error",
                           "detail": f"{type(error).__name__}: {error}"[:DETAIL_MAX]}
        code = 3
    from dell_lan_common import now_iso as _now

    result["finishedAt"] = _now()
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    print(f"lenovo publish-existing {result['outcome']} : {result['stage']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
