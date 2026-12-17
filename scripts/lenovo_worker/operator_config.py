"""Local queue-set config and checkout revision proof for the operator."""
from __future__ import annotations

import json
import os
import re
import subprocess
import stat
import sys
from itertools import combinations
from pathlib import Path

import reasons

SCHEMA = "lenovo-worker-queues/1"
COMMON = {"sharedDir", "trashDir", "smb", "python", "workerCwd",
          "workerPoll", "cleanerInterval"}
QUEUE = {"queueDir", "keyFile", "keyFormat", "stateDir"}
SHA = re.compile(r"[0-9a-f]{40}")
REVISION_SCHEMA = "lenovo-worker-revision/1"


class Refused(ValueError):
    """Stable public reason only; never raw path/credential diagnostics."""


def need(ok, reason):
    if not ok:
        raise Refused(reason)


def absolute(value, *, local=False):
    need(isinstance(value, str) and value and Path(value).is_absolute(), "absolute-path-required")
    p = Path(os.path.abspath(value))
    if local:
        need(reasons.cwd_safety(str(p)) == "local", "local-path-required")
        p = p.resolve()
        need(reasons.cwd_safety(str(p)) == "local", "local-path-required")
    return p


def overlaps(a, b):
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def read_json(path):
    try:
        with path.open("rb") as f:
            data = f.read(1024 * 1024 + 1)
        need(len(data) <= 1024 * 1024, "json-too-large")
        value = json.loads(data.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise Refused("json-unavailable") from error
    need(isinstance(value, dict), "json-object-required")
    return value


def normalized(raw, checkout):
    need(isinstance(raw, dict), "config-invalid")
    raw = {k: v for k, v in raw.items() if not k.startswith("$comment")}
    marker = raw.get("rolloutMarker")
    if marker is not None:
        marker = absolute(marker, local=True)
    if "queues" in raw or "schema" in raw:
        need(raw.get("schema") == SCHEMA and not set(raw) - COMMON - {"schema", "queues", "rolloutMarker"},
             "queue-schema-invalid")
        queues = raw.get("queues")
        need(isinstance(queues, dict) and "primary" in queues
             and not set(queues) - {"primary", "secondary"}, "queue-names-invalid")
        common = {k: raw[k] for k in COMMON if k in raw}
        configs = {}
        for name in ("primary", "secondary"):
            if name in queues:
                entry = queues[name]
                need(isinstance(entry, dict) and not set(entry) - COMMON - QUEUE, "queue-config-invalid")
                configs[name] = {**common, **entry}
    else:
        # Keep the old file format. Old Launch-Worker/launch.py also keeps
        # supporting its custom-command contract; the force operator does not.
        need(not set(raw) - COMMON - QUEUE - {"workerDir", "rolloutMarker"}, "legacy-config-unsupported")
        configs = {"primary": {k: raw[k] for k in COMMON | QUEUE if k in raw}}
    for c in configs.values():
        for key in ("queueDir", "sharedDir", "keyFile", "trashDir", "stateDir"):
            c[key] = str(absolute(c.get(key), local=key in ("keyFile", "trashDir", "stateDir")))
        c["workerDir"] = str(checkout / "scripts" / "lenovo_worker")
        c["workerCwd"] = str(absolute(c.get("workerCwd") or str(checkout), local=True))
        c["python"] = str(absolute(c.get("python") or sys.executable, local=True))
        c["keyFormat"] = c.get("keyFormat", "raw")
        need(c["keyFormat"] in ("raw", "base64") and isinstance(c.get("smb"), dict), "queue-config-invalid")
        for key, default, high in (("workerPoll", 5, 300), ("cleanerInterval", 300, 3600)):
            v = c.get(key, default)
            need(type(v) in (int, float) and 0 < v <= high
                 and (key == "workerPoll" or v >= 1), "interval-invalid")
            c[key] = v
    rows = list(configs.values())
    queues = [Path(c["queueDir"]) for c in rows]
    shares = [Path(c["sharedDir"]) for c in rows]
    states = [Path(c["stateDir"]) for c in rows]
    keys = [Path(c["keyFile"]) for c in rows]
    trash = [Path(c["trashDir"]) for c in rows]
    for group in (queues, states, keys):
        need(not any(overlaps(a, b) for a, b in combinations(group, 2)), "queues-not-independent")
    need(not any(q == s or s.is_relative_to(q) for q in queues for s in shares), "queue-share-overlap")
    need(not any(overlaps(a, b) and a != b for a, b in combinations(shares, 2)), "nested-shares")
    for p in states + trash + keys:
        need(not any(overlaps(p, root) for root in [checkout, *queues, *shares]), "local-layout-overlap")
    need(not any(overlaps(a, b) for a in states for b in trash + keys)
         and not any(overlaps(a, b) for a in trash for b in keys), "local-layout-overlap")
    for a, b in combinations(rows, 2):
        if a["sharedDir"] == b["sharedDir"]:
            need(all(a[k] == b[k] for k in ("trashDir", "cleanerInterval", "workerCwd")),
                 "shared-cleaner-config-conflict")
        else:
            need(not overlaps(Path(a["trashDir"]), Path(b["trashDir"])), "trash-overlap")
    return configs, marker


def verify_filesystem_layout(configs):
    """Check actual mounted aliases after normal launch preflight, not on Stop."""
    rows = list(configs.values())
    for a, b in combinations(rows, 2):
        for key in ("queueDir", "keyFile"):
            need(not Path(a[key]).samefile(b[key]), "queues-not-independent")
        if Path(a["sharedDir"]).samefile(b["sharedDir"]):
            need(a["sharedDir"] == b["sharedDir"], "shared-alias-use-one-spelling")
    queues = [Path(c["queueDir"]).resolve(strict=True) for c in rows]
    shares = [Path(c["sharedDir"]).resolve(strict=True) for c in rows]
    need(not any(overlaps(a, b) for a, b in combinations(queues, 2)), "queues-not-independent")
    need(not any(q == s or s.is_relative_to(q) for q in queues for s in shares), "queue-share-overlap")
    need(not any(overlaps(a, b) and a != b for a, b in combinations(shares, 2)), "nested-shares")
    for c in rows:
        for key in ("keyFile", "stateDir", "trashDir"):
            need(not any(overlaps(Path(c[key]).resolve(), root) for root in queues + shares),
                 "local-layout-overlap")


def current_marker_path(checkout):
    return checkout.parent / (checkout.name + ".worker-revision.json")


def revision(checkout, marker=None):
    def git(*args, refusal="checkout-unverified"):
        p = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
        need(p.returncode == 0, refusal)
        return p.stdout.strip()

    need(Path(git("rev-parse", "--show-toplevel")).resolve() == checkout, "checkout-unverified")
    head = git("rev-parse", "--verify", "HEAD")
    # Detached or dirty checkouts are never silently presented as deployed.
    branch = git("symbolic-ref", "--short", "HEAD", refusal="checkout-detached-or-unverified")
    need(SHA.fullmatch(head) and branch and not git("status", "--porcelain"), "checkout-dirty-or-unverified")
    updating = Path(str(marker or current_marker_path(checkout)) + ".updating")
    updating_recover = Path(str(updating) + ".recover")

    def check_updating():
        for guard in (updating, updating_recover):
            try:
                guard.lstat()
            except FileNotFoundError:
                continue
            raise Refused("rollout-stale")

    check_updating()
    if marker is None:
        candidate = current_marker_path(checkout)
        try:
            candidate.lstat()
        except FileNotFoundError:
            # Re-check after absent: writer creates .updating before moving marker
            # and removes .updating only after publishing the replacement.
            check_updating()
            try:
                candidate.lstat()
            except FileNotFoundError:
                pass
            else:
                marker = candidate
        else:
            marker = candidate
    if marker is None:
        candidates = [p for pattern in ("rollout-*.receipt.json", "dual-rollout-*.receipt.json")
                      for p in checkout.parent.glob(pattern) if p.is_file()]
        if candidates:
            ordered = sorted(((p.stat().st_mtime_ns, p) for p in candidates), key=lambda x: x[0], reverse=True)
            need(len(ordered) == 1 or ordered[0][0] != ordered[1][0], "rollout-marker-ambiguous")
            marker = ordered[0][1]
    result = {"head": head, "branch": branch, "rolloutMarker": "absent"}
    if marker is not None:
        info = marker.lstat()
        need(stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
             "rollout-marker-unverified")
        receipt = read_json(marker)
        if receipt.get("schema") == "two-host-dual-host/1":
            need(receipt.get("verdict") in ("updated", "already-current"), "rollout-stale")
            receipt = receipt.get("taskRunner")
        need(isinstance(receipt, dict) and receipt.get("schema") in ("two-host-rollout-host/1", REVISION_SCHEMA)
             and receipt.get("verdict") in ("updated", "already-current")
             and receipt.get("head") == head == receipt.get("targetSha")
             and receipt.get("branch") == branch and receipt.get("clean") is True
             and isinstance(receipt.get("checkout"), str)
             and Path(receipt["checkout"]).resolve() == checkout, "rollout-stale")
        if receipt["schema"] == REVISION_SCHEMA:
            need(branch == "main" and receipt.get("originMain") == head
                 and git("rev-parse", "--verify", "refs/remotes/origin/main") == head, "rollout-stale")
        result["rolloutMarker"] = "verified"
    return result
