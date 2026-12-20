"""Read-only queue-depth metrics shared by status commands (stdlib only).

The calculation is deliberately filesystem-local and side-effect free: it
never reads envelope contents, validates MACs, creates/removes files, takes a
lock or runs recovery.  Callers that need authenticated job evidence use the
existing signed queue readers; this module only reports bounded queue pressure
without enumerating the ``results/`` history directory.

Metric contract (``queue-metrics/1`` keys)
------------------------------------------
``pending_count``
    Integer. Jobs published under ``jobs/`` that have no ``claims/`` record
    and no completed ``results/`` record.
``active_count``
    Integer. Published jobs with a ``claims/`` record and no completed
    ``results/`` record (job-bound, unfinished leases).
``retained_count``
    Integer. All ``claims/`` records without a completed ``results/`` record,
    including an orphan claim without a matching published job.  Claims are
    immutable evidence in this queue, so retained claims remain counted until
    a result exists; age never releases ownership.
``queue_depth``
    Integer. ``pending_count + active_count``: unfinished published jobs.
    Completed jobs (with a result file) are never included, even though their
    immutable job/claim history files remain on disk.
``active_job_age_sec``
    Non-negative float seconds, or ``None``.  Age of the oldest active
    (job-bound, unfinished) claim measured at ``measured_at`` using the claim
    file's mtime as the only available time source (no key is supplied, so a
    sealed ``claimed_at`` cannot be verified here).  ``None`` means no active
    claim is present, not "zero seconds old".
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

Units and unknown values are part of the return shape; keys are stable so
``t-lan status`` and ``t-gitlab status`` can embed the same object verbatim.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

_JOB_FILE_RE = re.compile(r"^[0-9a-f]{32}\.json$")


def _measured_at(now_epoch: float) -> str:
    return datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(
        timespec="microseconds")


def _unknown(measured_at: str) -> dict:
    return {
        "queue_depth": None,
        "active_job_age_sec": None,
        "pending_count": None,
        "active_count": None,
        "retained_count": None,
        "measured_at": measured_at,
    }


def _scan_json_ids(directory: Path, *, required: bool) -> tuple[set[str], dict[str, float]]:
    """Return valid 32-hex ``*.json`` file ids and mtimes without reading files.

    Raises OSError for any unreadable/unexpected directory state so callers
    fail closed to ``None`` metrics instead of reporting a false empty queue.
    """
    ids: set[str] = set()
    mtimes: dict[str, float] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if _JOB_FILE_RE.fullmatch(name) is None:
                    continue
                if not entry.is_file():
                    continue
                stat = entry.stat()
                job_id = name[:-5]
                ids.add(job_id)
                mtimes[job_id] = float(stat.st_mtime)
    except FileNotFoundError:
        if required:
            raise
        return set(), {}
    return ids, mtimes


def _result_exists(results_dir: Path, job_id: str) -> bool:
    return (results_dir / f"{job_id}.json").is_file()


def queue_metrics(queue_root: Path) -> dict:
    """Return the bounded read-only metrics object for one queue root.

    ``queue_root`` is the owner-provided queue directory containing the
    canonical ``jobs/`` and ``results/`` directories (and optional
    ``claims/``).  The function never mutates the queue and never walks
    ``results/`` entries; it only probes result existence for pending and
    claimed ids.  See the module docstring for exact key units and semantics.
    """
    queue_root = Path(queue_root)
    try:
        now_epoch = time.time()
        measured_at = _measured_at(now_epoch)
        if not queue_root.is_dir():
            return _unknown(measured_at)
        jobs_dir = queue_root / "jobs"
        results_dir = queue_root / "results"
        claims_dir = queue_root / "claims"
        if not jobs_dir.is_dir() or not results_dir.is_dir():
            return _unknown(measured_at)
        if claims_dir.exists() and not claims_dir.is_dir():
            return _unknown(measured_at)

        job_ids, _ = _scan_json_ids(jobs_dir, required=True)
        claim_ids, claim_mtimes = _scan_json_ids(claims_dir, required=False)
        if not jobs_dir.is_dir() or not results_dir.is_dir():
            return _unknown(measured_at)

        pending_ids = {
            job_id for job_id in job_ids
            if job_id not in claim_ids
            and not _result_exists(results_dir, job_id)
        }
        retained_ids = {
            claim_id for claim_id in claim_ids
            if not _result_exists(results_dir, claim_id)
        }
        active_ids = retained_ids & job_ids
        pending_count = len(pending_ids)
        active_count = len(active_ids)
        retained_count = len(retained_ids)
        age: float | None = None
        if active_ids:
            oldest = min(claim_mtimes[job_id] for job_id in active_ids)
            age = round(max(0.0, now_epoch - oldest), 3)
        return {
            "queue_depth": pending_count + active_count,
            "active_job_age_sec": age,
            "pending_count": pending_count,
            "active_count": active_count,
            "retained_count": retained_count,
            "measured_at": measured_at,
        }
    except OSError:
        try:
            measured_at = _measured_at(time.time())
        except (OSError, OverflowError, ValueError):
            measured_at = ""
        return _unknown(measured_at)
