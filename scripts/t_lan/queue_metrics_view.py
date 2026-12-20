"""Flatten shared read-only queue metrics for status CLI payloads.

The metric calculation itself lives in ``scripts/lan_bridge/queue_metrics.py``.
This adapter only invokes it for one concrete queue root and exposes the six
public keys at the top level of ``t-lan status`` and ``t-gitlab status``.
Unknown or unavailable metrics stay ``None`` (never an empty-queue zero).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

QUEUE_METRIC_KEYS = (
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
)

_QUEUE_METRICS_PATH = Path(__file__).resolve().parents[1] / "lan_bridge" / "queue_metrics.py"
_loaded_module: ModuleType | None = None


def unknown_queue_metrics() -> dict[str, Any]:
    return {key: None for key in QUEUE_METRIC_KEYS}


def _queue_metrics_module() -> ModuleType:
    """Load the sibling real module without depending on caller sys.path setup."""
    global _loaded_module
    # Preserve the documented module seam used by existing callers/tests that
    # explicitly inject ``queue_metrics`` via sys.modules; normal status paths
    # never rely on an injected stub.
    injected = sys.modules.get("queue_metrics")
    if injected is not None:
        return injected
    if _loaded_module is None:
        spec = importlib.util.spec_from_file_location("t_lan_queue_metrics", _QUEUE_METRICS_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"queue metrics module unavailable: {_QUEUE_METRICS_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _loaded_module = module
    return _loaded_module


def queue_metrics_fields(queue_root: Path | str | None) -> dict[str, Any]:
    """Return flattened metrics for one queue, or explicit unknown values."""
    if queue_root is None or not str(queue_root).strip():
        return unknown_queue_metrics()
    try:
        raw = _queue_metrics_module().queue_metrics(Path(queue_root))
    except Exception:
        return unknown_queue_metrics()
    if not isinstance(raw, dict):
        return unknown_queue_metrics()
    return {key: raw.get(key) for key in QUEUE_METRIC_KEYS}
