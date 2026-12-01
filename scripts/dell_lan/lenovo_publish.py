#!/usr/bin/env python3
"""Lenovo side: import the staged task bundle and push the branch only.

Branch-only transport: bundle import, branch preflight against the exact
remote target ref, SHA-verified push, and readback. No MR create/update,
no undraft, no pipeline wait. MR steps run separately through
``t-gitlab`` on Lenovo (``create-mr``/``set-draft``); Dell prepares
history and MR contents.

Exit codes: ``0`` published/observed, ``1`` refused, ``2`` usage, ``3`` unknown.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from dell_lan_common import (
    DETAIL_MAX, PUBLISH_RESULT_SCHEMA, Stop, now_iso, git, git_ok,
)
from lenovo_bundle import ACTIONS, bundle_tip, import_once, validated, verify_bundle
from lenovo_publish_flow import load_description
from lenovo_remote import push, require, remote_head, verify_push_destination, branch_preflight


def isolated_publish(request, bundle, result):
    with tempfile.TemporaryDirectory(prefix="isolated-push-") as directory:
        repo = Path(directory)
        git(repo, "init", "--bare", "-q")
        git(repo, "remote", "add", "origin", f"https://{request['host']}/{request['project']}.git")
        verify_push_destination(request, repo)
        if request["reconcileOnly"]:
            result["stage"] = "reconcile"
            observed = remote_head(repo, request["branch"])
            if observed != request["expectedCommit"]:
                raise Stop("push-unknown", verdict="unknown", code=3, detail="remote branch differs")
            result["push"] = {"remote": "origin", "branch": request["branch"],
                              "localSha": request["expectedCommit"], "observedRemoteSha": observed,
                              "exitCode": None}
            result["outcome"] = "observed"
            return
        require(request, "import")
        result["stage"] = "import"
        ok, heads = git_ok(repo, "bundle", "list-heads", str(bundle))
        advertised = [line.split() for line in heads.splitlines() if line.strip()]
        if not ok or [x for x in advertised if len(x) == 2 and x[1] == "HEAD"] != [[request["expectedCommit"], "HEAD"]]:
            raise Stop("artifact-mismatch", detail="bundle HEAD differs from expected commit")
        ok, _ = git_ok(repo, "fetch", "-q", str(bundle), "HEAD:refs/isolated/task")
        if not ok:
            raise Stop("bundle-unreadable", detail="cannot fetch bundle HEAD")
        parents = git(repo, "rev-list", "--parents", "-n", "1", "refs/isolated/task").split()
        if parents != [request["expectedCommit"], request["expectedRemoteSha"]]:
            raise Stop("artifact-mismatch", detail="commit must have exactly the expected parent")
        result["import"] = {"commit": request["expectedCommit"], "matches": True}
        result["stage"] = "preflight"
        branch_preflight(request, repo, result)
        result["stage"] = "push"
        push(request, repo, result)
        result["stage"] = "readback"
        result["outcome"] = "ok"


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="lenovo_publish.py", description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--reconcile", action="store_true",
                        help="read-only probe: observe the remote branch, never write")
    parser.add_argument("--flow-dir", type=Path, default=None,
                        help="retired: gitlab-mr-flow dir is no longer used")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse(argv)
    result = {"schema": PUBLISH_RESULT_SCHEMA, "outcome": "refused", "stage": "request",
              "token": None, "authorized": [], "bundle": None, "import": None,
              "preflight": None, "push": None, "mr": None, "identity": None,
              "undraft": None, "pipeline": {"waited": False, "polled": False},
              "missing": None,
              "error": None, "finishedAt": now_iso()}
    code = 0
    try:
        if args.flow_dir is not None:
            raise Stop("usage", code=2, detail="--flow-dir is retired; use t-gitlab via the signed transport")
        request = validated(Path(args.request), args.request_sha256, args.reconcile)
        result["token"] = request["token"]
        result["authorized"] = request["authorized"]
        if request["reconcileOnly"]:
            require(request, "reconcile")
        if request.get("descriptionFile"):
            request["descriptionText"] = load_description(request, verify_binding=True)
        if request.get("state") != "branch":
            raise Stop("retired-use-t-gitlab", detail=(
                "combined MR publish is retired: push the branch via state=branch, "
                "then run t-gitlab create-mr/set-draft via the signed transport")[:DETAIL_MAX])
        result["stage"] = "bundle"
        bundle = verify_bundle(request, result)
        if request.get("isolatedPush"):
            isolated_publish(request, bundle, result)
            result["finishedAt"] = now_iso()
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0
        tip = bundle_tip(Path(request["lenovoCheckout"]), bundle)
        if request["reconcileOnly"]:
            result["stage"] = "reconcile"
            repo = Path(request["lenovoWorktree"])
            if not repo.is_dir():
                repo = Path(request["lenovoCheckout"])
            verify_push_destination(request, repo)
            observed = remote_head(repo, request["branch"])
            if observed != request["expectedCommit"]:
                raise Stop("push-unknown", verdict="unknown", code=3,
                           detail="remote branch is absent, unreadable, or differs")
            result["push"] = {"remote": "origin", "branch": request["branch"],
                              "localSha": request["expectedCommit"],
                              "observedRemoteSha": observed, "exitCode": None}
            result["outcome"] = "observed"
        else:
            result["stage"] = "import"
            worktree = import_once(request, bundle, tip, result)
            result["stage"] = "preflight"
            verify_push_destination(request, worktree)
            branch_preflight(request, worktree, result)
            result["stage"] = "push"
            push(request, worktree, result)
            observed = (result.get("push") or {}).get("observedRemoteSha")
            if str(observed or "").lower() != request["expectedCommit"]:
                raise Stop("push-unknown", verdict="unknown", code=3,
                           detail="remote branch head is not the task commit after push")
            result["stage"] = "readback"
            result["outcome"] = "ok"
            result["finishedAt"] = now_iso()
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            print("lenovo publish ok : readback", file=sys.stderr)
            return 0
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
    result["finishedAt"] = now_iso()
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    print(f"lenovo publish {result['outcome']} : {result['stage']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

# Re-exported for existing callers/tests: intake lives in lenovo_bundle.
__all__ = ["ACTIONS", "bundle_tip", "import_once", "parse", "main", "validated", "verify_bundle"]
