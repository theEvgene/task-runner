"""Read-only queue metrics attachment for ``t-gitlab status`` payloads."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from t_lan.queue_metrics_view import queue_metrics_fields

from .bridge_stage import default_config_path


def status_queue_root(args: Any, named_cfg: dict[str, Any] | None, record: dict[str, Any]) -> Path | None:
    """Best-effort concrete queue for read-only status metrics, never live I/O."""
    if named_cfg and named_cfg.get("queue_dir"):
        return Path(str(named_cfg["queue_dir"]))
    route = record.get("bridge_route")
    if isinstance(route, dict) and route.get("queue_dir"):
        return Path(str(route["queue_dir"]))
    explicit = getattr(args, "queue", None)
    if explicit:
        return Path(str(explicit))
    cfg_path = Path(args.config) if getattr(args, "config", None) else default_config_path()
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, dict) and raw.get("queue_dir"):
            return Path(str(raw["queue_dir"]))
    env_queue = os.environ.get("T_GITLAB_QUEUE")
    return Path(str(env_queue)) if env_queue else None


def gitlab_status_metrics(args: Any, named_cfg: dict[str, Any] | None, record: dict[str, Any]) -> dict[str, Any]:
    return queue_metrics_fields(status_queue_root(args, named_cfg, record))
