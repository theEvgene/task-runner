"""Advisory MR diagnostics collection for overview and existing MR mutations."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .core_ci import read_approvals
from .gitlab_client import GitLabClient
from .models import parse_mr_url

_UNSET = object()


def _safe_call(fn: Any) -> Any:
    try:
        return fn()
    except Exception:
        return None


def _diagnose(
    mr: dict[str, Any] | None,
    *,
    approvals: Any,
    discussions: Any,
    checks: Any,
    pipeline: Any,
    target: str,
) -> dict[str, Any] | None:
    try:
        from . import mr_diagnostics
    except ImportError:
        return None
    result = mr_diagnostics.diagnose(
        mr,
        approvals=approvals,
        discussions=discussions,
        checks=checks,
        pipeline=pipeline,
        target=target,
    )
    if not isinstance(result, dict):
        return None
    return {
        "issues": result.get("issues", []),
        "unknown": result.get("unknown", []),
    }


def collect(
    client: GitLabClient,
    target: str,
    mr: dict[str, Any] | None = None,
    *,
    approvals: Any = _UNSET,
    discussions: Any = _UNSET,
    checks: Any = _UNSET,
    pipeline: Any = _UNSET,
) -> dict[str, Any] | None:
    """Collect advisory diagnostics for an existing MR, failing soft on any error."""
    try:
        from . import mr_diagnostics  # noqa: F401
    except ImportError:
        return None
    try:
        ident = parse_mr_url(target)
        host, proj, iid, canonical = (
            ident["host"],
            ident["project_encoded"],
            ident["iid"],
            ident["url"],
        )
        mr_raw = mr if isinstance(mr, dict) else _safe_call(
            lambda: client.get(host, f"/projects/{proj}/merge_requests/{iid}")
        )
        if not isinstance(mr_raw, dict):
            mr_raw = None
        sha = str((mr_raw or {}).get("sha") or "").lower()

        tasks: dict[str, Any] = {}
        if approvals is _UNSET:
            tasks["approvals"] = lambda: read_approvals(client, host, proj, iid, sha) if sha else None
        if discussions is _UNSET:
            tasks["discussions"] = lambda: client.paginate(
                host, f"/projects/{proj}/merge_requests/{iid}/discussions"
            ).get("items")
        if checks is _UNSET:
            checks = None
        if pipeline is _UNSET:
            head_pipe = (mr_raw or {}).get("head_pipeline")
            if isinstance(head_pipe, dict):
                pipeline = head_pipe
            else:
                tasks["pipeline"] = lambda: client.paginate(
                    host, f"/projects/{proj}/merge_requests/{iid}/pipelines"
                ).get("items")

        results: dict[str, Any] = {}
        if tasks:
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futures = {k: pool.submit(_safe_call, fn) for k, fn in tasks.items()}
                for k, fut in futures.items():
                    results[k] = _safe_call(fut.result)

        app_raw = results.get("approvals") if approvals is _UNSET else approvals
        disc_raw = results.get("discussions") if discussions is _UNSET else discussions
        chk_raw = results.get("checks") if checks is _UNSET else checks
        pipe_raw = results.get("pipeline") if pipeline is _UNSET else pipeline

        return _diagnose(
            mr_raw,
            approvals=app_raw,
            discussions=disc_raw,
            checks=chk_raw,
            pipeline=pipe_raw,
            target=canonical,
        )
    except Exception:
        return None
