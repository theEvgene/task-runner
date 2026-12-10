"""Reuse the pinned first-import verifier for a fresh signed remote branch observation."""
from __future__ import annotations

import os
import re
import shutil
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from .sync_base_core import SyncError

DELL = Path(__file__).resolve().parents[1] / "dell_lan"
if str(DELL) not in sys.path:
    sys.path.insert(0, str(DELL))

from dell_first_import import blank, verify_dell_driver  # noqa: E402
from dell_first_import_verify import import_once, verify_artifacts, verify_payload  # noqa: E402
from dell_lan_common import (Stop, default_bridge_dir, fetch_verified, load_bridge,  # noqa: E402
                             read_key, sha256_file, verify_first_job)

MAX_AGE_SECONDS = 300
INIT_DEFAULT_BRANCH = "dell-sync-transient"
PINS = ("expected_lenovo_driver_sha256", "expected_dell_driver_sha256",
        "expected_lenovo_common_sha256", "expected_dell_common_sha256", "expected_bridge_sha256")


def transient_branch(branch):
    """An ``init.defaultBranch`` value that cannot equal the requested branch."""
    candidate = INIT_DEFAULT_BRANCH
    while candidate == branch:
        candidate += "-x"
    return candidate


@contextmanager
def transient_init_branch(branch):
    """Pin ``init.defaultBranch`` for this process while the import runs.

    ``import_once`` creates a non-bare repository with a plain ``git init`` and
    then fetches the source ref into ``refs/heads/<branch>``. Git refuses to
    fetch into a branch checked out in a worktree -- including the unborn
    branch a host ``init.defaultBranch`` creates -- so a host default equal to
    the source branch blocked the import before any proof ran. The
    ``GIT_CONFIG_*`` entries below are process-local: they override, and never
    write, global or system Git config, and they are appended so a caller's own
    entries survive. ``import_once`` still checks out the verified source tip,
    so the repository handed to the rest of sync-base stays a working tree.
    """
    try:
        count = max(int(os.environ.get("GIT_CONFIG_COUNT", "0")), 0)
    except ValueError:
        count = 0
    names = ("GIT_CONFIG_COUNT", f"GIT_CONFIG_KEY_{count}", f"GIT_CONFIG_VALUE_{count}")
    saved = {name: os.environ.get(name) for name in names}
    os.environ["GIT_CONFIG_COUNT"] = str(count + 1)
    os.environ[f"GIT_CONFIG_KEY_{count}"] = "init.defaultBranch"
    os.environ[f"GIT_CONFIG_VALUE_{count}"] = transient_branch(branch)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            raise ValueError()
        return stamp.astimezone(timezone.utc)
    except (ValueError, TypeError) as error:
        raise SyncError("source-time-unverified", 3) from error


class VerifiedSource:
    def __init__(self, repo, evidence):
        self.repo, self.evidence = repo, evidence
        self.tip = evidence["sha"]

    def assert_fresh(self, *, after=None, exclude_job=None):
        observed = timestamp(self.evidence["exported_at"])
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if not 0 <= age <= MAX_AGE_SECONDS:
            raise SyncError("fresh-source-export-required", 3)
        if exclude_job == self.evidence["job_id"] or (after and timestamp(self.evidence["started_at"]) <= timestamp(after)):
            raise SyncError("post-plan-source-export-required", 3)


def acquire(config, job_id, scratch):
    first = config["first_import"]
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise SyncError("source-job-id-required", 2)
    if any(not isinstance(first.get(pin), str) or not re.fullmatch(r"[0-9a-f]{64}", first[pin]) for pin in PINS):
        raise SyncError("first-import-pins-required", 2)
    args = SimpleNamespace(**{**first, "remote_url": config["gitlab_remote"], "branch": config["branch"],
                              "job_id": job_id, "repo_out": scratch / "source", "repo": config["anchor_repo"],
                              "provenance": first.get("provenance", "live")})
    receipt = blank(args)
    try:
        bridge_dir = Path(first["bridge_dir"]) if first.get("bridge_dir") else default_bridge_dir()
        verify_dell_driver(args, receipt, bridge_dir)
        bridge = load_bridge(bridge_dir)
        receipt["bridge"]["freshness"] = "verified-pinned"
        queue, shared = Path(first["queue"]), Path(first["shared"])
        key = read_key(bridge, queue, Path(first["key_file"]), first.get("key_format", "raw"),
                       repos=[args.repo_out, Path(args.repo), *map(Path, config["local_repos"])], shared=shared)
        job = verify_first_job(bridge, queue, key, job_id)
        payload = fetch_verified(bridge, queue, key, job_id, 30, 1)
        exported = verify_payload(payload, args, receipt, job)
        bundle = verify_artifacts(exported, args, receipt, payload)
        source = VerifiedSource(args.repo_out, {"sha": exported["tipSha"], "job_id": job_id,
                                "remote": exported["remoteUrl"], "ref": exported["refFull"],
                                "exported_at": exported.get("exportedAt"), "started_at": payload.get("started_at"),
                                "finished_at": payload.get("finished_at"),
                                "bundle_sha256": exported["sha256"], "manifest_sha256": exported["manifestDigest"],
                                "provenance": args.provenance})
        source.assert_fresh()
        if not (timestamp(source.evidence["started_at"]) <= timestamp(source.evidence["exported_at"])
                <= timestamp(source.evidence["finished_at"]) <= datetime.now(timezone.utc)):
            raise SyncError("source-time-unverified", 3)
        # Pin the exact bytes in a private local copy before invoking Git.
        local_bundle = scratch / "source.bundle"
        shutil.copyfile(bundle, local_bundle)
        if local_bundle.stat().st_size != exported["bytes"] or sha256_file(local_bundle) != exported["sha256"]:
            raise SyncError("source-bundle-changed")
        with transient_init_branch(args.branch):
            import_once(local_bundle, exported, args, receipt)
        if receipt["repo"]["head"] != source.tip:
            raise SyncError("source-tip-unverified")
        return source
    except Stop as error:
        raise SyncError(error.reason, error.code) from error
