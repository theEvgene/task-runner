"""Flatten shared read-only queue metrics for status CLI payloads.

The metric calculation itself lives in ``scripts/lan_bridge/queue_metrics.py``.
This adapter only invokes it for one concrete queue root and exposes the six
public keys at the top level of ``t-lan status`` and ``t-gitlab status``.
Unknown or unavailable metrics stay ``None`` (never an empty-queue zero).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

QUEUE_METRIC_KEYS = (
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
)


def unknown_queue_metrics() -> dict[str, Any]:
    return {key: None for key in QUEUE_METRIC_KEYS}


def queue_metrics_fields(queue_root: Path | str | None) -> dict[str, Any]:
    """Return flattened metrics for one queue, or explicit unknown values."""
    if queue_root is None or not str(queue_root).strip():
        return unknown_queue_metrics()
    try:
        import queue_metrics as metrics_module

        raw = metrics_module.queue_metrics(Path(queue_root))
    except Exception:
        return unknown_queue_metrics()
    if not isinstance(raw, dict):
        return unknown_queue_metrics()
    return {key: raw.get(key) for key in QUEUE_METRIC_KEYS}
