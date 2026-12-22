"""Read-only Lenovo queue/worker snapshot (stdlib only).

Builds one JSON-serializable screen model from the signed queue and launcher
state; never publishes, seals, deletes, kills, retries or mutates anything.
A claim is ownership only (waiting/unconfirmed), no verified result and no
signed lease is unknown, an unverifiable file is refused, an unreadable queue
is lost, a pid is up only with a matching command line, and output carries
ids/states/counts/timings only: never commands, output, keys or secrets.
"""

from __future__ import annotations

import re
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import wait as _wait
from queue_evidence import iso_utc, read_record, release_matches, timestamp

SNAPSHOT_SCHEMA = "lenovo-queue-status/1"
_JOB_ID_CHARS = set("0123456789abcdef")
# Small queues stay full; large queues verify newest recent + unresolved ids.
FULL_SCAN_LIMIT = 32
MAX_UNRESOLVED = 100


class ScanTimeout(Exception):
    pass


def _load_sibling(name: str, filename: str):
    path = Path(__file__).resolve().parent.parent / filename
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_bridge = _load_sibling("lenovo_screen_bridge", "lan_bridge/lan_bridge.py")
_claim = _load_sibling("lenovo_screen_claim", "lan_bridge/job_claim.py")
_proc = _load_sibling("lenovo_screen_proc", "lenovo_worker/proc.py")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_id(name: str) -> bool:
    return (len(name) == 32 and set(name) <= _JOB_ID_CHARS
            and name not in (".", ".."))


def _list_entries(directory: Path, *, optional=False):
    """Names plus enumeration mtimes; unreadable is not normal."""
    try:
        with os.scandir(directory) as scan:
            found = []
            for entry in scan:
                if not entry.name.endswith(".json"):
                    continue
                job_id = entry.name[:-5]
                if not _valid_id(job_id):
                    continue
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    mtime = 0
                found.append((job_id, mtime))
    except FileNotFoundError:
        return [], None if optional else "directory unreadable"
    except OSError:
        return [], "directory unreadable"
    found.sort()
    return found, None


def _emit(progress, **event) -> None:
    if progress is not None:
        try:
            progress(event)
        except Exception:
            pass


def _deadline_s(job: dict | None) -> int | None:
    """Project the observer's signed execution budget into the screen."""
    deadline = _wait._signed_deadline(job)
    return deadline["seconds"] if deadline else None


def _result_terminal(payload: dict) -> dict:
    """Project only display fields from the observer's classification."""
    info = _wait.classify_result(payload)
    return {"outcome": info["outcome"], "status": info["status"],
            "exitCode": info["exit_code"], "timedOut": info["timed_out"],
            "truncated": info["output_truncated"]}


def _age_s(claimed_at: object, now_epoch: float) -> float | None:
    if not isinstance(claimed_at, str) or not claimed_at:
        return None
    try:
        moment = datetime.fromisoformat(claimed_at)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return max(0.0, now_epoch - moment.timestamp())
    except (OSError, OverflowError, ValueError):
        return None


def _role_state(state_dir: Path | None, role: str, spec: dict) -> dict:
    """One launcher role: up only with a matching command line.

    Delegates the identity check to the launcher's own ``proc.inspect_role``:
    running -> up, absent/stale -> stopped, ambiguous -> unknown, never a
    guess.
    """
    if state_dir is None:
        return {"role": role, "state": "unknown",
                "detail": "state dir not configured: role unproven"}
    try:
        result = _proc.inspect_role(state_dir, role, **spec)
    except Exception:
        return {"role": role, "state": "unknown",
                "detail": f"state unreadable for {role}: role unproven"}
    state = {"running": "up", "absent": "stopped",
             "stale": "stopped"}.get(result["state"], "unknown")
    entry = {"role": role, "state": state, "detail": result["detail"]}
    if result.get("pid") is not None:
        entry["pid"] = result["pid"]
    return entry


def _default_role_specs(queue: Path) -> dict:
    """CLI-only defaults: marker plus the queue the screen is watching."""
    return {"worker": {"marker": "worker.py",
                       "binding_subset": {"queue": str(queue)}},
            "cleaner": {"marker": "cleaner.py"}}


def _classify_job(queue: Path, job_id: str, key: bytes,
                  now_epoch: float, *, listed: set[str]) -> dict:
    """One job entry: terminal result first, release/lease evidence separately."""
    def read(folder, kind):
        if folder not in listed:
            return None, None, "absent"
        return read_record(_bridge, queue, folder, job_id, key, kind, True)

    def mark(folder, field=None, value=None):
        return timestamp(queue / folder / (job_id + ".json"), field, value)

    def refused(folder, detail, job_proof="not read", result_proof="absent"):
        return {"id": job_id, "outcome": "refused", "confirmed": False,
                "detail": detail, "proof": {"result": result_proof, "job": job_proof,
                                             "lease": "not read"}, **mark(folder)}

    job, digest, job_proof = read("jobs", "job")
    result, result_digest, result_proof = read("results", "result")
    if result_proof == "unverifiable":
        return refused("results", "result file unverifiable: not evidence of any terminal state",
                       job_proof, result_proof)

    # A release must bind result and request/claim; a bad release cannot
    # erase a separately verified terminal result.
    release, _, release_proof = read("releases", "release")
    if result is None and release_proof != "absent":
        return refused("releases", "release without verified result: not terminal evidence", job_proof)

    if result is not None:
        terminal = _result_terminal(result)
        # Keep the legacy fields, but never print arbitrary payload strings.
        if terminal["status"] not in ("ok", "completed", "error", "failed", "timeout"):
            terminal["status"] = None
        if type(terminal["exitCode"]) is not int:
            terminal["exitCode"] = None
        entry = {"id": job_id, "outcome": "finished", "confirmed": True,
                 "terminal": terminal,
                 "detail": f"verified terminal result ({terminal['outcome']})",
                 "proof": {"result": "signed", "job": job_proof, "lease": "not read"},
                 **mark("results", "finished_at", result.get("finished_at"))}
        if release_proof != "absent":
            claim, _, lease_proof = read("claims", "claim")
            valid = (lease_proof == "signed"
                     and _claim.claim_matches(claim, job_id=job_id, job_envelope_sha256=digest)
                     and release_matches(release, claim, job_id, digest, result_digest))
            entry["release"] = {"state": "verified" if valid else "unverified",
                                **mark("releases", "released_at",
                                       release.get("released_at") if valid else None)}
        return entry

    if job_proof == "unverifiable":
        return refused("jobs", "signed request unverifiable on this host: the present file is not evidence",
                       job_proof)
    if job is None:
        # Orphan auxiliary records do not establish ownership.
        folder = next((name for name in ("claims", "starts") if name in listed), None)
        if folder:
            return refused(folder, "auxiliary record without verified request", job_proof)
        return {"id": job_id, "outcome": "unknown", "confirmed": False,
                "detail": "no verified result and no signed request for this id",
                "proof": {"result": "absent", "job": "absent", "lease": "not read"},
                **mark("jobs")}

    claim, _, lease_proof = read("claims", "claim")
    waiting = (claim is not None and lease_proof == "signed"
               and _claim.claim_matches(claim, job_id=job_id,
                                        job_envelope_sha256=digest))
    if not waiting and lease_proof != "absent":
        return refused("claims", "claim unverifiable or not bound to request", job_proof)
    if not waiting and "starts" in listed:
        return refused("starts", "start without verified claim", job_proof)
    entry = {"id": job_id, "confirmed": False,
             "proof": {"result": "absent", "job": "signed",
                       "lease": "signed" if waiting else lease_proof},
             "deadlineS": _deadline_s(job)}
    if not waiting:
        return {**entry, "outcome": "unknown",
                "detail": "signed request without a signed lease and without a "
                          "verified result: not evidence the job is held, done "
                          "or failed; re-read the SAME id, never resubmit it",
                **mark("jobs")}

    owner = claim["owner"]
    start, _, _ = read("starts", "start")
    start_ok = (
        isinstance(start, dict)
        and start.get("schema") == "lenovo-job-start/1"
        and start.get("job_envelope_sha256") == digest
        and isinstance(claim.get("resources"), list)
        and start.get("resources") == claim["resources"]
        and start.get("generation") == claim["generation"]
        and isinstance(start.get("owner"), dict)
        and start["owner"].get("instance") == owner["instance"]
        and type(start["owner"].get("pid")) is int
        and start["owner"]["pid"] == owner["pid"]
        and type(start.get("child_pid")) is int and start["child_pid"] > 0)
    alive = _proc.is_alive(owner["pid"])
    claimed_at = iso_utc(claim.get("claimed_at"))
    entry.update({
        "outcome": "waiting",
        "observedOwner": {"instance": owner["instance"] if re.fullmatch(
            r"[0-9a-f]{32}", owner["instance"]) else "redacted", "pid": owner["pid"]},
        "ownerAlive": alive,
        "startConfirmed": start_ok,
        "claimedAt": claimed_at,
        "ageS": _age_s(claimed_at, now_epoch),
        "detail": "a signed lease holds this job (ownership, not liveness)"
                  + ("" if start_ok else "; start record unconfirmed")
                  + ("" if alive else "; owner process not observed alive"
                     + " (outcome still unknown, never success)"),
        **(mark("starts", "started_at", start.get("started_at")) if start_ok
           else mark("claims", "claimed_at", claimed_at)),
    })
    return entry


def build_snapshot(queue: Path | str, key: bytes,
                   state_dir: Path | str | None = None,
                   recent_limit: int = 10,
                   now_epoch: float | None = None,
                   role_specs: dict[str, dict] | None = None,
                   progress=None,
                   timeout_s: float | None = None) -> dict:
    """Assemble the whole screen model without touching the queue's state."""
    queue = Path(queue)
    state_path = Path(state_dir) if state_dir is not None else None
    specs = role_specs or _default_role_specs(queue)
    now_epoch = time.time() if now_epoch is None else float(now_epoch)
    deadline = time.monotonic() + float(timeout_s) if timeout_s else None
    limit = max(0, int(recent_limit))
    snapshot: dict = {"schema": SNAPSHOT_SCHEMA, "at": _now_iso(),
                      "queue": os.fspath(queue)}
    seen, newest = {}, {}
    unreadable = False
    folders = ("jobs", "results", "claims", "starts", "releases")
    for position, folder in enumerate(folders, 1):
        entries, note = _list_entries(queue / folder,
                                      optional=folder not in ("jobs", "results"))
        unreadable |= note is not None
        _emit(progress, phase="listing", folder=folder,
              done=position, total=len(folders))
        for job_id, mtime in entries:
            seen.setdefault(job_id, set()).add(folder)
            newest[job_id] = max(newest.get(job_id, 0), mtime)
        if deadline is not None and time.monotonic() > deadline:
            raise ScanTimeout("queue scan")
    if unreadable:
        snapshot["connection"] = {
            "state": "lost",
            "detail": "share unavailable/queue dirs unreadable; nothing below is health evidence"}
        snapshot.update({"worker": _role_state(state_path, "worker",
                                               specs["worker"]),
                         "cleaner": _role_state(state_path, "cleaner",
                                               specs["cleaner"]),
                         "counts": {"active": 0, "pending": 0,
                                    "finished": 0, "refused": 0,
                                    "unknown": 0},
                         "active": [], "pending": [], "recent": [],
                         "refused": [], "released": [], "releaseIssues": [],
                         "recentUnreleased": [],
                         "scan": {"mode": "unavailable", "limit": limit,
                                  "candidates": 0, "scanned": 0, "skipped": 0},
                         "recentNote": "queue unreadable: no recent data"})
        return snapshot
    snapshot["connection"] = {"state": "ok",
                              "detail": "queue dirs readable; states depend on "
                                        "verified evidence"}
    if len(seen) <= FULL_SCAN_LIMIT:
        selected = set(seen)
    else:
        def order(job_id):
            return newest.get(job_id, 0), job_id
        windows = {True: [], False: []}
        for name in sorted((n for n, f in seen.items() if "results" in f),
                           key=order, reverse=True):
            windows["releases" in seen[name]].append(name)
        leftover = sorted((n for n, f in seen.items() if "results" not in f),
                          key=order, reverse=True)
        selected = set(windows[True][:limit] + windows[False][:limit]
                       + leftover[:MAX_UNRESOLVED])
    skipped = len(seen) - len(selected)
    _emit(progress, phase="selected", scanned=len(selected),
          candidates=len(seen), skipped=skipped)
    active, refused, unknown, finished = [], [], [], []
    checked = 0
    for job_id, listed in sorted(seen.items()):
        if job_id not in selected:
            continue
        if deadline is not None and time.monotonic() > deadline:
            raise ScanTimeout("queue scan")
        checked += 1
        _emit(progress, phase="scanning", done=checked, total=len(selected))
        try:
            entry = _classify_job(queue, job_id, key, now_epoch, listed=listed)
        except Exception:
            entry = {"id": job_id, "outcome": "unknown", "confirmed": False,
                     "detail": "job could not be verified on this read: "
                               "not evidence of any state",
                     "proof": {"result": "not read", "job": "not read",
                               "lease": "not read"},
                     **timestamp(queue / sorted(listed)[0] / (job_id + ".json"))}
        ({"waiting": active, "unknown": unknown, "refused": refused,
          "finished": finished}.get(entry["outcome"], unknown)).append(entry)

    def result_order(entry):
        return entry["timestamp"] or "", entry["id"]

    def project(entry):
        return {**{k: entry[k] for k in ("id", "confirmed", "terminal",
                                         "timestamp", "timestampSource")},
                "outcome": entry["terminal"]["outcome"],
                **({"release": entry["release"]} if "release" in entry else {})}

    ordered = [project(entry) for entry in sorted(finished, key=result_order, reverse=True)]
    recent = ordered[:limit]
    released = [e for e in ordered if e.get("release", {}).get("state") == "verified"]
    release_issues = [e for e in ordered if e.get("release", {}).get("state") == "unverified"]
    recent_unreleased = [e for e in ordered if "release" not in e][:limit]
    counts = {"active": len(active), "pending": len(unknown),
              "finished": len(finished), "refused": len(refused),
              "unknown": len(unknown)}
    snapshot.update({
        "worker": _role_state(state_path, "worker", specs["worker"]),
        "cleaner": _role_state(state_path, "cleaner", specs["cleaner"]),
        "counts": counts, "active": active, "pending": unknown,
        "refused": refused, "recent": recent, "released": released,
        "releaseIssues": release_issues, "recentUnreleased": recent_unreleased,
        "scan": {"mode": "bounded-recent" if skipped else "full",
                 "limit": limit, "candidates": len(seen),
                 "scanned": len(selected), "skipped": skipped}})
    if skipped:
        snapshot["recentNote"] = (
            f"scan limited for speed: checked {len(selected)} of {len(seen)} "
            f"entries ({skipped} older skipped for speed)")
    return snapshot


def render_text(snapshot: dict, interval_s: object = None) -> str:
    """One human screen: states and counts only, no secrets, no liveness."""
    lines = []
    title = f"Lenovo queue screen @ {snapshot.get('at', '?')}"
    if interval_s is not None:
        title += f" (refresh every {interval_s}s; Ctrl+C to stop)"
    lines += [title, "=" * len(title), ""]
    conn = snapshot.get("connection", {})
    lines.append(f"Queue: {snapshot.get('queue', '?')} -- "
                 f"{str(conn.get('state', '?')).upper()}: "
                 f"{conn.get('detail', '')}")
    for role in ("worker", "cleaner"):
        info = snapshot.get(role, {})
        pid = f" pid {info['pid']}" if "pid" in info else ""
        lines.append(f"{role.capitalize()}: {info.get('state', '?')}{pid} "
                     f"-- {info.get('detail', '')}")
    counts = snapshot.get("counts", {})
    lines += ["",
              f"Active: {counts.get('active', 0)} | Pending/unknown: "
              f"{counts.get('unknown', 0)} | Finished results: "
              f"{counts.get('finished', 0)} | Refused: "
              f"{counts.get('refused', 0)}",
              ""]
    actives = snapshot.get("active", [])
    if actives:
        lines.append("Active jobs (lease-held; ownership, NOT liveness):")
        for entry in actives:
            owner = entry.get("observedOwner", {})
            start = ("start confirmed" if entry.get("startConfirmed")
                     else "start UNCONFIRMED")
            alive = ("owner observed alive"
                     if entry.get("ownerAlive") else "owner NOT observed "
                     "alive (outcome still unknown)")
            age = (f", age {entry['ageS']:.0f}s" if entry.get("ageS")
                   is not None else "")
            deadline = (f", budget {entry['deadlineS']}s"
                        if entry.get("deadlineS") is not None else "")
            lines.append(f"  {entry['id']} owner={owner.get('instance')}/"
                         f"{owner.get('pid')} {start}; {alive}{age}"
                         f"{deadline}")
    else:
        lines.append("Active jobs: none observed.")
    unknowns = snapshot.get("pending", [])
    if unknowns:
        lines.append("Pending/unknown (no verified lease or terminal result):")
        lines += [f"  {e['id']}" for e in unknowns]
    refused = snapshot.get("refused", [])
    if refused:
        lines.append("Refused (present but unverifiable; not evidence):")
        lines += [f"  {e['id']} -- {e.get('detail', '')}" for e in refused]
    recent = snapshot.get("recent", [])
    if recent:
        lines.append("Recent verified results:")
        for entry in recent:
            term = entry.get("terminal", {})
            lines.append(f"  {entry['id']} {entry['outcome']} "
                         f"(status={term.get('status')} "
                         f"exit={term.get('exitCode')} "
                         f"timed_out={term.get('timedOut')})")
    else:
        lines.append("Recent verified results: none.")
    if snapshot.get("recentNote"):
        lines.append(snapshot["recentNote"])
    if snapshot.get("listNote"):
        lines.append(snapshot["listNote"])
    lines += ["",
              "Legend: waiting = signed lease holds the job (ownership, not "
              "liveness); unknown = no verified result/lease; refused = "
              "unverifiable file; finished = verified result only; "
              "connection lost = queue unreadable, nothing is healthy; "
              "unconfirmed start/owner = active job whose execution cannot "
              "be proven.",
              "This screen changes nothing: no stop, no restart, no retry, "
              "no recovery."]
    return "\n".join(lines) + "\n"


def snapshot_json(snapshot: dict) -> str:
    return json.dumps(snapshot, ensure_ascii=False, indent=2,
                      sort_keys=True)
