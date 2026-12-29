"""Authenticated durable claims and the bounded worker supervisor."""

from __future__ import annotations

import importlib.util
import math
import os
import re
import sys
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

import job_lifecycle

CLAIM_SCHEMA = "lenovo-job-claim/1"
START_SCHEMA = "lenovo-job-start/1"
ID_SUFFIX = ".json"
_JOB_NAME = re.compile(r"[0-9a-f]{32}" + re.escape(ID_SUFFIX))

_CLAIM_SHAPE = None


def _claim_shape() -> object:
    """The shared claim predicate from the canonical bridge client.

    Loaded by path (like the bridge itself) so this module never depends on
    import order or on a copy of the claim fields here. One predicate means
    the worker and an observer cannot drift into two validators.
    """
    global _CLAIM_SHAPE
    if _CLAIM_SHAPE is None:
        path = Path(__file__).resolve().parent.parent / "lan_bridge" / "job_claim.py"
        spec = importlib.util.spec_from_file_location(
            "lenovo_worker_job_claim", str(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CLAIM_SHAPE = module
    return _CLAIM_SHAPE


@dataclass(frozen=True)
class PreparedJob:
    job_id: str
    command: str
    workdir: str
    timeout_seconds: int
    output_limit: int
    dialect: str | None
    return_files: list
    return_files_invalid: bool
    resources: tuple[str, ...]
    envelope_sha256: str


def _job_name(name: str) -> bool:
    return _JOB_NAME.fullmatch(name) is not None


def _completed(results: Path, names: set[str]) -> set[str]:
    # Only trust exact regular-file hits for this scan. Path.exists below
    # retains filesystem case rules and follows links for everything else.
    try:
        with os.scandir(results) as entries:
            # Bound enumeration when old results vastly outnumber jobs.
            return {entry.name for entry in islice(entries, 2 * len(names))
                    if entry.name in names and entry.is_file(follow_symlinks=False)}
    except OSError:
        return set()


def pending(queue: Path) -> list[str]:
    jobs = queue / "jobs"
    try:
        with os.scandir(jobs) as entries:
            names = {entry.name for entry in entries
                     if _job_name(entry.name) and entry.is_file()}
    except OSError:
        try:
            names = {path.name for path in jobs.iterdir()
                     if _job_name(path.name) and path.is_file()}
        except OSError as error:
            print(f"worker: cannot list jobs ({error})", file=sys.stderr)
            return []
    if not names:
        return []
    results = queue / "results"
    completed = _completed(results, names)
    # Timestamps only guide scan order. Claims and admission remain authoritative.
    ordered = []
    for name in names - completed:
        if (results / name).exists():
            continue
        try:
            mtime = (jobs / name).stat().st_mtime_ns
        except FileNotFoundError:
            continue
        except OSError:
            # Keep jobs with unavailable metadata eligible after dated jobs.
            mtime = float("inf")
        ordered.append((mtime, name[:-len(ID_SUFFIX)]))
    return [job_id for _, job_id in sorted(ordered)]


def batch_exit(counts: dict) -> int:
    if counts.get("refused") or counts.get("failed"):
        return 2
    return 3 if counts.get("owned") or counts.get("unknown") else 0


def validate_claim(payload: dict, prepared: PreparedJob) -> bool:
    return _claim_shape().claim_matches(
        payload, job_id=prepared.job_id,
        job_envelope_sha256=prepared.envelope_sha256,
        resources=prepared.resources)


def read_claim(queue: Path, prepared: PreparedJob, bridge: object,
               key: bytes) -> dict:
    raw = bridge.read(str(queue / "claims"), prepared.job_id)
    payload = bridge.open_envelope(raw, key, "claim", prepared.job_id)
    if not validate_claim(payload, prepared):
        raise ValueError("claim does not match authenticated job/resource identity")
    return payload


def claim_job(queue: Path, prepared: PreparedJob, owner_id: str,
              bridge: object, key: bytes, now,
              generation: str | None = None) -> str:
    """Publish a MAC-bound claim; never trust mere filename existence."""

    if (queue / "results" / f"{prepared.job_id}.json").exists():
        return "skipped"
    claim = {
        "schema": CLAIM_SCHEMA, "kind": "claim", "id": prepared.job_id,
        "owner": {"instance": owner_id, "pid": os.getpid()},
        "generation": generation or uuid.uuid4().hex,
        "claimed_at": now(), "resources": list(prepared.resources),
        "job_envelope_sha256": prepared.envelope_sha256,
        "state": "owned-unknown-until-signed-result",
    }
    try:
        bridge.publish(str(queue / "claims"), prepared.job_id,
                       bridge.seal(claim, key))
        return "claimed"
    except bridge.JobExistsError:
        try:
            read_claim(queue, prepared, bridge, key)
        except Exception:
            print(f"worker: refusing invalid claim for {prepared.job_id}",
                  file=sys.stderr)
            return "refused"
        return "owned"
    except Exception as error:
        print(f"worker: cannot claim job {prepared.job_id} ({error})",
              file=sys.stderr)
        return "failed"


def validate_start(payload: dict, prepared: PreparedJob,
                     generation: str) -> bool:
    owner = payload.get("owner")
    child_pid = payload.get("child_pid")
    return (
        payload.get("schema") == START_SCHEMA
        and payload.get("kind") == "start"
        and payload.get("id") == prepared.job_id
        and payload.get("generation") == generation
        and isinstance(owner, dict)
        and isinstance(owner.get("instance"), str) and owner["instance"]
        and isinstance(owner.get("pid"), int)
        and not isinstance(owner["pid"], bool)
        and isinstance(child_pid, int) and not isinstance(child_pid, bool)
        and child_pid > 0
        and payload.get("resources") == list(prepared.resources)
        and payload.get("job_envelope_sha256") == prepared.envelope_sha256)


def publish_start(queue: Path, prepared: PreparedJob, owner: dict,
                  generation: str, child_pid: int, bridge: object,
                  key: bytes, now) -> str:
    """Durably bind the spawned child pid to this exact claim attempt."""

    record = {
        "schema": START_SCHEMA, "kind": "start", "id": prepared.job_id,
        "owner": {"instance": owner["instance"], "pid": owner["pid"]},
        "generation": generation,
        "child_pid": int(child_pid),
        "started_at": now(), "resources": list(prepared.resources),
        "job_envelope_sha256": prepared.envelope_sha256,
    }
    try:
        bridge.publish(str(queue / "starts"), prepared.job_id,
                       bridge.seal(record, key))
        return "published"
    except bridge.JobExistsError:
        try:
            raw = bridge.read(str(queue / "starts"), prepared.job_id)
            existing = bridge.open_envelope(
                raw, key, "start", prepared.job_id)
            if (validate_start(existing, prepared, generation)
                    and existing.get("owner") == record["owner"]
                    and existing.get("child_pid") == int(child_pid)):
                return "published"
        except Exception:
            pass
        print(f"worker: refusing conflicting start for {prepared.job_id}",
              file=sys.stderr)
        raise ValueError("conflicting start record")


def read_start(queue: Path, prepared: PreparedJob, generation: str,
               bridge: object, key: bytes) -> dict:
    raw = bridge.read(str(queue / "starts"), prepared.job_id)
    payload = bridge.open_envelope(raw, key, "start", prepared.job_id)
    if not validate_start(payload, prepared, generation):
        raise ValueError("start record does not match claim attempt")
    return payload


def run_bounded(jobs: Iterable[PreparedJob], max_active: int,
                claim, execute) -> dict[str, int]:
    counts: dict[str, int] = {}
    active: dict[Future, PreparedJob] = {}
    source = iter(jobs)
    waiting: list[PreparedJob] = []
    exhausted = False
    with ThreadPoolExecutor(max_workers=max_active,
                            thread_name_prefix="lenovo-job") as pool:
        while waiting or active or not exhausted:
            while len(active) < max_active:
                # Reconsider blocked jobs first, then scan the unseen suffix
                # only until a compatible job is available.
                for index, prepared in enumerate(chain(waiting, source)):
                    if index == len(waiting):
                        waiting.append(prepared)
                    if any(job_lifecycle.resources_overlap(
                            prepared.resources, job.resources)
                           for job in active.values()):
                        continue
                    break
                else:
                    exhausted = True
                    break
                if any(future.done() for future in active):
                    break
                waiting.pop(index)
                outcome = claim(prepared)
                if outcome == "claimed":
                    active[pool.submit(execute, prepared)] = prepared
                else:
                    counts[outcome] = counts.get(outcome, 0) + 1
            if active:
                completed, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in completed:
                    prepared = active.pop(future)
                    try:
                        outcome = future.result()
                    except Exception as error:
                        print(f"worker: job {prepared.job_id} ended unknown "
                              f"({error})", file=sys.stderr)
                        outcome = "unknown"
                    counts[outcome] = counts.get(outcome, 0) + 1
                    if outcome == "unknown":
                        # An unproven descendant may still own any resource.
                        # Finish already-active neighbors, but admit no more.
                        waiting.clear()
                        # Preserve validation and refusal counts for the snapshot.
                        for _ in source:
                            pass
                        exhausted = True
            elif waiting:
                raise RuntimeError("worker admission stalled")
    return counts


@contextmanager
def watch_jobs(jobs: Path):
    """Arm before scanning. A filename change only requests a fresh scan."""
    if os.name != "nt":
        yield time.sleep
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    first = kernel.FindFirstChangeNotificationW
    first.argtypes = (wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD)
    first.restype = wintypes.HANDLE
    close = kernel.FindCloseChangeNotification
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD

    # FILE_NOTIFY_CHANGE_FILE_NAME includes the immutable rename. Missing
    # directories and unsupported shares keep the configured polling cadence.
    handle = first(str(jobs), False, 1)
    if handle == wintypes.HANDLE(-1).value:
        yield time.sleep
        return

    def wait_for_job(seconds):
        status = wait(handle, math.ceil(seconds * 1000))
        if status not in (0, 258):  # WAIT_OBJECT_0, WAIT_TIMEOUT
            time.sleep(seconds)

    try:
        yield wait_for_job
    finally:
        close(handle)


def run_batch(queue: Path, key: bytes, max_active: int,
              previous: tuple[int, int] | None,
              prepare_job, claim_job_fn, run_prepared, monotonic) -> dict:
    """Scan, prepare and admit one batch with per-claim timing and generation."""
    if isinstance(max_active, bool) or not 1 <= int(max_active) <= 2:
        raise ValueError("max_active must be 1 or 2")
    counts = {"sealed": 0, "skipped": 0, "refused": 0, "failed": 0}
    scanning = monotonic()
    job_ids = pending(queue)
    preparing = monotonic()
    preparation = 0.0
    preparation_end = None

    def candidates():
        nonlocal preparation, preparation_end
        started = preparing
        for index, job_id in enumerate(job_ids):
            if index:
                started = monotonic()
            prepared = prepare_job(queue, key, job_id)
            finished = monotonic()
            preparation += finished - started
            if index + 1 == len(job_ids):
                preparation_end = finished
            if isinstance(prepared, str):
                counts[prepared] += 1
            else:
                yield prepared

    batch = {"pending_scan_ms": int((preparing - scanning) * 1000)}
    if previous is not None:
        batch["previous_iteration_ms"], batch["poll_delay_ms"] = previous
    owner_id = uuid.uuid4().hex
    claims = {}

    def claim(prepared: PreparedJob) -> str:
        generation = uuid.uuid4().hex
        claiming = monotonic()
        outcome = claim_job_fn(
            queue, prepared, key, owner_id, generation)
        if outcome == "claimed":
            stages = {**batch, "claim_ms": int((monotonic() - claiming) * 1000)}
            if preparation_end is None:
                stages["prefix_prepare_ms"] = int(preparation * 1000)
                stages["prefix_wait_ms"] = int(
                    (claiming - preparing - preparation) * 1000)
            else:
                stages["batch_prepare_ms"] = int(preparation * 1000)
                stages["admission_wait_ms"] = int((claiming - preparation_end) * 1000)
            claims[prepared.job_id] = (generation, stages)
        return outcome

    outcomes = run_bounded(
        candidates(), int(max_active),
        claim,
        lambda prepared: run_prepared(
            queue, key, prepared, *claims[prepared.job_id]))
    for outcome, count in outcomes.items():
        counts[outcome] = counts.get(outcome, 0) + count
    return counts
