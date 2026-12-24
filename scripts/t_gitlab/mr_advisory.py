"""Fail-soft MR advisory diagnostics collector."""
from __future__ import annotations

from typing import Any

from .gitlab_client import GitLabClient


def collect(client: GitLabClient, target: dict[str, Any], mr: dict[str, Any]) -> dict[str, Any]:
    """Collect advisory diagnostics from an existing MR ref and raw readback, failing soft."""
    try:
        raw = mr if isinstance(mr, dict) else {}
        ref = target if isinstance(target, dict) else {}
        head_pipeline = raw.get("head_pipeline") if isinstance(raw.get("head_pipeline"), dict) else {}
        diagnostics: dict[str, Any] = {
            "ok": True,
            "mr_url": str(ref.get("url") or raw.get("web_url") or ""),
            "iid": raw.get("iid") if raw.get("iid") is not None else ref.get("iid"),
            "state": raw.get("state"),
            "draft": bool(raw.get("draft")),
            "merge_status": raw.get("detailed_merge_status") or raw.get("merge_status"),
            "has_conflicts": bool(raw.get("has_conflicts")),
            "blocking_discussions_resolved": raw.get("blocking_discussions_resolved"),
            "head_pipeline_status": head_pipeline.get("status"),
        }
        return diagnostics
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
        }
