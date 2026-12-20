"""Read-only queue-depth metrics shared by status commands (stdlib only).

The calculation is deliberately filesystem-local and side-effect free: it
never reads envelope contents, validates MACs, creates/removes files, takes a
lock or runs recovery.  Callers that need authenticated job evidence use the
existing signed queue readers; this module only reports bounded queue pressure
without enumerating the ``results/`` history directory.

Metric contract (``queue-metrics/1`` keys)
------------------------------------------
``pending_count``
    Integer. Published jobs under ``jobs/`` that have no ``claims/`` record
    and no completed ``results/`` record.
``active_count``
    Integer. Published jobs under ``jobs/`` with a matching ``claims/``
    record, no completed ``results/`` record, and a claim file mtime at most
    ``STALE_CLAIM_AGE_SECONDS`` (600 s, matching the protocol
    ``MAX_EXECUTION_TIMEOUT_SECONDS``) old at ``measured_at``.  Canonical
    workers publish a claim before spawning, so a fresh signed lease is active
    ownership even when a durable ``starts/`` record has not been written yet.
``retained_count``
    Integer. Unresolved claims that are not active: orphan ``claims/``
    records without a matching published job (always outside ``queue_depth``),
    plus job-bound unfinished claims whose file mtime age exceeds
    ``STALE_CLAIM_AGE_SECONDS``.  A stale job-bound claim is retained pressure
    evidence instead of active ownership, but it is still an unfinished
    published job and therefore stays in ``queue_depth``.  This classification
    is a read-only heuristic: it never releases, renews, expires or recovers a
    claim.  ``pending_count``, ``active_count`` and ``retained_count`` are
    disjoint, so no real job id is counted twice.
``queue_depth``
    Integer. ``pending_count + active_count`` plus stale job-bound retained
    claims: every unfinished published job, whether its claim is absent, fresh
    or stale-retained.  Completed jobs (with a result file) are never
    included, even though their immutable job/claim history files remain on
    disk.  Orphan claims are not published jobs and never add to depth.
``active_job_age_sec``
    Non-negative float seconds, or ``None``.  Age of the oldest active
    (non-stale) claim measured relative to ``measured_at`` using the claim
    file's mtime as the only available time source (no key is supplied, so a
    sealed ``claimed_at`` cannot be verified here).  Retained claims, whether
    orphan or stale job-bound, never contribute to age.  ``None`` means no
    active claim is present (or the queue state is unknown), not "zero seconds
    old".
``measured_at``
    UTC ISO-8601 timestamp (microsecond precision, ``+00:00``) at which the
    observation was completed.  All ages are relative to this instant.

Unknown-state semantics
-----------------------
If the queue root is unavailable (absent, not a directory, missing required
``jobs/`` or ``results/`` directories, or unreadable/inconsistent on scan),
every metric except ``measured_at`` is ``None``.  An unknown state is never
reported as an empty queue: an empty but readable queue reports ``0`` counts,
``queue_depth == 0`` and ``active_job_age_sec is None``.  Missing optional
legacy auxiliary directories (``claims/``) are an empty claim set only when
the required queue directories are readable.

History bound
-------------
At most ``MAX_SCAN_ENTRIES`` directory entries are visited in total across
``jobs/`` and ``claims/``, counting every entry (valid records, temporary
files and unrelated names alike).  Result existence is probed at most once per
unique discovered id.  Exceeding the cap returns the unknown-state object
instead of scanning an unbounded history.

Units and unknown values are part of the return shape; keys are stable so
``t-lan status`` and ``t-gitlab status`` can embed the same object verbatim.
"""

from __future__ import annotations

import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

#: Hard cap on total directory entries examined per call across jobs+claims.
MAX_SCAN_ENTRIES = 4096

#: Age after which a job-bound claim is reported as retained pressure evidence
#: instead of active ownership.  Mirrors the protocol execution cap
#: ``job_payload.MAX_EXECUTION_TIMEOUT_SECONDS`` without importing the sibling.
STALE_CLAIM_AGE_SECONDS = 600

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class _ScanOverflow(Exception):
    """Internal signal: more filesystem entries than the bounded scan allows."""


def _measured_at(now_epoch: float) -> str:
    return datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(
        timespec="microseconds")


def _safe_measured_at() -> str:
    try:
        return _measured_at(time.time())
    except (OSError, OverflowError, ValueError):
        return ""


def _unknown(measured_at: str | None = None) -> dict:
    return {
        "queue_depth": None,
        "active_job_age_sec": None,
        "pending_count": None,
        "active_count": None,
        "retained_count": None,
        "measured_at": (_safe_measured_at()
                        if measured_at is None else measured_at),
    }


def _is_dir(path: Path) -> bool:
    try:
        info = path.stat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode)


def _exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _scan_json_ids(
    directory: Path,
    *,
    required: bool,
    remaining: int,
) -> tuple[set[str], dict[str, float], int]:
    """Return valid 32-hex lowercase job ids and claim mtimes, bounded.

    Every directory entry consumes the shared entry budget, including
    non-canonical names and temporary files.  Raises OSError for any
    unreadable/unexpected directory state and ``_ScanOverflow`` once the hard
    cap is exceeded, so callers fail closed to ``None`` metrics instead of
    reporting a false empty queue.
    """
    ids: set[str] = set()
    mtimes: dict[str, float] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if remaining <= 0:
                    raise _ScanOverflow
                remaining -= 1
                name = entry.name
                if not name.endswith(".json"):
                    continue
                job_id = name[:-5]
                if _JOB_ID_RE.fullmatch(job_id) is None:
                    continue
                if not entry.is_file():
                    continue
                info = entry.stat()
                ids.add(job_id)
                mtimes[job_id] = float(info.st_mtime)
    except FileNotFoundError:
        if required:
            raise
        return set(), {}, remaining
    return ids, mtimes, remaining


def _result_exists(results_dir: Path, job_id: str) -> bool:
    try:
        info = os.stat(results_dir / f"{job_id}.json")
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode)


def queue_metrics(queue_root: Path) -> dict:
    """Return the bounded read-only metrics object for one queue root.

    ``queue_root`` is the owner-provided queue directory containing the
    canonical ``jobs/`` and ``results/`` directories (and optional
    ``claims/``).  The function never mutates the queue and never walks
    ``results/`` entries; it only probes result existence for discovered job
    and claim ids.  See the module docstring for exact key units, disjoint
    counts, unknown-on-overflow semantics and how active age is measured.
    """
    queue_root = Path(queue_root)
    try:
        if not _is_dir(queue_root):
            return _unknown()
        jobs_dir = queue_root / "jobs"
        results_dir = queue_root / "results"
        claims_dir = queue_root / "claims"
        if not _is_dir(jobs_dir) or not _is_dir(results_dir):
            return _unknown()
        claims_present = _exists(claims_dir)
        if claims_present and not _is_dir(claims_dir):
            return _unknown()

        remaining = MAX_SCAN_ENTRIES
        job_ids, _, remaining = _scan_json_ids(
            jobs_dir, required=True, remaining=remaining)
        claim_ids, claim_mtimes, remaining = _scan_json_ids(
            claims_dir, required=False, remaining=remaining)
        if not _is_dir(jobs_dir) or not _is_dir(results_dir):
            return _unknown()
        if claims_present and not _is_dir(claims_dir):
            return _unknown()

        completed_ids = {
            job_id for job_id in job_ids | claim_ids
            if _result_exists(results_dir, job_id)
        }
        unresolved = (job_ids | claim_ids) - completed_ids
        pending_ids = unresolved & (job_ids - claim_ids)
        job_claim_ids = unresolved & job_ids & claim_ids
        orphan_ids = unresolved & (claim_ids - job_ids)

        # The observation instant is the completion time: ages below are
        # relative to this exact measured_at value.
        now_epoch = time.time()
        measured_at = _measured_at(now_epoch)
        active_ids: set[str] = set()
        stale_job_claim_ids: set[str] = set()
        oldest_active_mtime: float | None = None
        for job_id in job_claim_ids:
            mtime = claim_mtimes[job_id]
            claim_age = max(0.0, now_epoch - mtime)
            if claim_age > STALE_CLAIM_AGE_SECONDS:
                stale_job_claim_ids.add(job_id)
            else:
                active_ids.add(job_id)
                if oldest_active_mtime is None or mtime < oldest_active_mtime:
                    oldest_active_mtime = mtime
        retained_ids = orphan_ids | stale_job_claim_ids
        age: float | None = None
        if oldest_active_mtime is not None:
            age = round(max(0.0, now_epoch - oldest_active_mtime), 3)
        return {
            "queue_depth": (len(pending_ids) + len(active_ids)
                            + len(stale_job_claim_ids)),
            "active_job_age_sec": age,
            "pending_count": len(pending_ids),
            "active_count": len(active_ids),
            "retained_count": len(retained_ids),
            "measured_at": measured_at,
        }
    except (_ScanOverflow, OSError, OverflowError, ValueError):
        return _unknown()
