"""Lenovo rollout handoff: revision pin, Desktop links, one signed-result-gated restart."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

import desktop_worker
import launch_lock
from operator_config import (Refused, absolute, current_marker_path, normalized, need,
                             read_json, revision, REVISION_SCHEMA, SHA)
from rollout_evidence import TOKEN, find_job, settled
from restart_task import native_schedule, independent

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HANDOFF_SCHEMA = "lenovo-worker-handoff/1"
TICKET_SCHEMA = "lenovo-worker-restart/1"
DELAY, WINDOW = 5, 25


def reason(error):
    return str(error) if isinstance(error, Refused) else "worker-handoff-unavailable"


def read_config(checkout, path):
    path = Path(path)
    need(path == absolute(str(path), local=True) and launch_lock.plain_path(path, stat.S_ISREG),
         "restart-config-unverified")
    need(not path.is_relative_to(checkout), "config-inside-checkout")
    with path.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    need(len(raw) <= 1024 * 1024, "config-too-large")
    document = json.loads(raw.decode("utf-8-sig"))
    configs, explicit = normalized(document, checkout)
    root = path.parent / "rollout-restarts"
    marker = Path(document["rolloutMarker"]) if explicit is not None else current_marker_path(checkout)
    for candidate in (root, marker):
        # Do not silently follow a leaf symlink or junction to another owner.
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            pass
        else:
            need(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
                 "handoff-layout-conflict")
    root, marker = (absolute(str(p), local=True) for p in (root, marker))
    protected = [checkout]
    for c in configs.values():
        protected.extend(Path(c[k]).resolve() for k in ("queueDir", "sharedDir", "stateDir", "trashDir", "keyFile"))
    for p in (path, root, marker):
        need(not any(p.is_relative_to(r) or r.is_relative_to(p) for r in protected), "handoff-layout-conflict")
    need(marker != path and not marker.is_relative_to(root) and not root.is_relative_to(marker),
         "handoff-layout-conflict")
    return configs, marker, root, hashlib.sha256(raw).hexdigest()


def verify_published(checkout, target):
    git = desktop_worker.git
    need(SHA.fullmatch(target) and Path(git(checkout, "rev-parse", "--show-toplevel")).resolve() == checkout
         and git(checkout, "symbolic-ref", "--short", "HEAD") == "main"
         and git(checkout, "rev-parse", "HEAD") == git(checkout, "rev-parse", "refs/remotes/origin/main") == target
         and not git(checkout, "status", "--porcelain"), "rollout-revision-unverified")


def write_json(path, data, *, replace=False):
    if not replace:
        with path.open("x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        return
    fd, name = tempfile.mkstemp(prefix=".worker-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def pin_revision(checkout, target, marker):
    verify_published(checkout, target)
    need(marker == absolute(str(marker), local=True) and marker.parent.is_dir(),
         "revision-marker-parent-unavailable")
    data = {"schema": REVISION_SCHEMA, "verdict": "updated", "checkout": str(checkout),
            "head": target, "targetSha": target, "originMain": target, "branch": "main", "clean": True}
    try:
        marker.lstat()
    except FileNotFoundError:
        write_json(marker, data)
    else:
        need(launch_lock.plain_path(marker, stat.S_ISREG), "revision-marker-conflict")
        previous = read_json(marker)
        owned_schema = previous.get("schema") == REVISION_SCHEMA or (
            previous.get("schema") == "two-host-rollout-host/1"
            and previous.get("host") == "lenovo"
        )
        prev_checkout = previous.get("checkout")
        same_checkout = False
        if isinstance(prev_checkout, str) and Path(prev_checkout).is_absolute():
            try:
                same_checkout = Path(prev_checkout).resolve(strict=True) == checkout.resolve(strict=True)
            except OSError:
                same_checkout = False
        need(owned_schema and same_checkout, "revision-marker-conflict")
        if previous != data:
            write_json(marker, data, replace=True)
    need(read_json(marker) == data and revision(checkout, marker)["head"] == target, "revision-marker-unverified")
    return {"state": "verified", "path": str(marker), "head": target, "checkout": str(checkout)}


def schedule(checkout, config_path, target, token, mode, *,
             sync=desktop_worker.synchronize, scheduler=native_schedule, clock=time.time):
    receipt = {"schema": HANDOFF_SCHEMA, "state": "refused", "reason": None,
               "token": token, "targetSha": target, "jobId": None,
               "marker": None, "shortcuts": None, "restart": None}
    try:
        need(TOKEN.fullmatch(token) and mode in ("single", "dual"), "handoff-token-invalid")
        checkout = checkout.resolve(strict=True)
        verify_published(checkout, target)
        configs, marker, root, config_digest = read_config(checkout, config_path)
        job = find_job(configs, checkout, target, token, mode)
        receipt["jobId"] = job["jobId"]
        root.mkdir(exist_ok=True)
        need(launch_lock.plain_path(root, stat.S_ISDIR), "restart-state-unverified")
        with_lock = launch_lock.acquire(root, immediate=True)
        try:
            folder = root / token
            folder.mkdir()  # exclusive one-shot; never reuse an old ticket
            receipt["marker"] = pin_revision(checkout, target, marker)
            receipt["shortcuts"] = sync(checkout)
            need(receipt["shortcuts"]["state"] == "verified", "shortcuts-not-verified")
            need(read_config(checkout, config_path)[3] == config_digest, "restart-config-changed")
            verify_published(checkout, target)
            now = int(clock())
            ticket = {"schema": TICKET_SCHEMA, "checkout": str(checkout), "targetSha": target,
                      "token": token, "mode": mode, "job": job, "configSha256": config_digest,
                      "marker": str(marker), "notBefore": now + DELAY, "expiresAt": now + WINDOW}
            write_json(folder / "ticket.json", ticket)
            restart = scheduler(ticket)
            receipt["restart"] = restart
            need(restart == {"state": "scheduled", "taskName": "task-runner-worker-restart-" + token,
                             "notBefore": ticket["notBefore"], "expiresAt": ticket["expiresAt"]}
                 and clock() < ticket["notBefore"], "restart-scheduling-unverified")
            receipt["state"] = "scheduled"
        finally:
            launch_lock.release(with_lock)
    except Exception as error:
        receipt["reason"] = reason(error)
        receipt["state"] = "partial" if receipt["marker"] or receipt["shortcuts"] or receipt["restart"] else "refused"
    return receipt


def operator(intent, config_path, checkout):
    # The canonical noninteractive implementation behind Start/Stop-Worker.bat.
    from worker_operator import execute
    return execute(intent, config_path, checkout=checkout)


def run_restart(checkout, config_path, token, *, detached=independent, act=operator,
                clock=time.time, sleep=time.sleep, monotonic=time.monotonic):
    result = {"schema": "lenovo-worker-restart-result/1", "token": token, "state": "refused",
              "reason": None, "stop": None, "start": None}
    folder = None
    attempt = False
    receipt_owner = False
    lease = None
    try:
        need(TOKEN.fullmatch(token), "handoff-token-invalid")
        checkout = checkout.resolve(strict=True)
        configs, marker, root, config_digest = read_config(checkout, config_path)
        folder = root / token
        need(launch_lock.plain_path(root, stat.S_ISDIR) and launch_lock.plain_path(folder, stat.S_ISDIR),
             "restart-state-unverified")
        ticket_path = folder / "ticket.json"
        need(launch_lock.plain_path(ticket_path, stat.S_ISREG), "restart-ticket-unverified")
        ticket = read_json(ticket_path)
        need(ticket["schema"] == TICKET_SCHEMA and ticket["token"] == token
             and Path(ticket["checkout"]) == checkout and Path(ticket["marker"]) == marker
             and ticket["mode"] in ("single", "dual") and SHA.fullmatch(ticket["targetSha"])
             and ticket["configSha256"] == config_digest
             and type(ticket["notBefore"]) is int and type(ticket["expiresAt"]) is int
             and ticket["expiresAt"] - ticket["notBefore"] == WINDOW - DELAY,
             "restart-ticket-unverified")
        # Only the first invocation may own a terminal receipt; manual/repeated
        # scheduler delivery cannot overwrite it or dispatch a second restart.
        write_json(folder / "execution.json", {"token": token})
        receipt_owner = True
        # Independence is relative to the worker jobs this restart will stop,
        # never to the scheduler-owned Job Object that hosts every task.
        detached(configs)
        end = ticket["expiresAt"]
        need(ticket["notBefore"] - DELAY <= clock() < end, "restart-window-expired")
        deadline = monotonic() + min(WINDOW, end - clock())
        in_window = lambda: clock() < end and monotonic() < deadline
        # Only a green authenticated result and exact signed release open the gate.
        while in_window():
            if clock() >= ticket["notBefore"] and settled(ticket, configs):
                break
            sleep(0.2)
        else:
            raise Refused("rollout-result-not-settled")
        lease = launch_lock.acquire(root, immediate=True)
        target = ticket["targetSha"]
        need(read_config(checkout, config_path)[3] == config_digest, "restart-config-changed")
        verify_published(checkout, target)
        need(revision(checkout, marker)["head"] == target and in_window(), "restart-window-expired")
        # Replay refuses before the first destructive action.
        write_json(folder / "attempt.json", {"token": token, "targetSha": target})
        attempt = True
        result["stop"], code = act("stop", config_path, checkout)
        need(code == 0 and result["stop"]["outcome"] == "stopped", "restart-stop-unconfirmed")
        # Do not strand workers by timing out an already authorized stop/start;
        # report a budget overrun truthfully, but still enforce the revision pin.
        need(read_config(checkout, config_path)[3] == config_digest, "restart-config-changed")
        verify_published(checkout, target)
        need(revision(checkout, marker)["head"] == target, "restart-revision-changed")
        result["start"], code = act("start", config_path, checkout)
        need(code == 0 and result["start"]["outcome"] == "ready", "restart-start-unconfirmed")
        result["state"] = "restarted" if in_window() else "late"
        if result["state"] == "late":
            result["reason"] = "restart-budget-exceeded"
    except Exception as error:
        result["reason"] = reason(error)
        result["state"] = "partial" if attempt else "refused"
    finally:
        if lease is not None:
            try:
                launch_lock.release(lease)
            except Exception:
                result.update(state="partial", reason="restart-lock-release-unverified")
        # First terminal receipt only; a replay cannot replace the original.
        if receipt_owner:
            try:
                need(launch_lock.plain_path(folder, stat.S_ISDIR), "restart-state-unverified")
                write_json(folder / "restart-receipt.json", result)
            except Exception:
                result.update(state="partial", reason="restart-receipt-unavailable")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="intent", required=True)
    p = sub.add_parser("schedule")
    p.add_argument("--token", required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--mode", choices=("single", "dual"), required=True)
    sub.add_parser("run").add_argument("--token", required=True)
    args = parser.parse_args(argv)
    try:
        need(os.name == "nt" and os.environ.get("LOCALAPPDATA"), "windows-local-profile-required")
        config = Path(os.environ["LOCALAPPDATA"]) / "task-runner" / "lenovo-worker.json"
        result = (schedule(ROOT, config, args.sha, args.token, args.mode) if args.intent == "schedule"
                  else run_restart(ROOT, config, args.token))
    except (OSError, ValueError, RuntimeError) as error:
        result = {"state": "refused", "reason": reason(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] in ("scheduled", "restarted") else 2


if __name__ == "__main__":
    raise SystemExit(main())
