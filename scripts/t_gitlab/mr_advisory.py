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


def _fallback_diagnostics(reason: str = "unavailable") -> dict[str, Any]:
    return {"issues": [], "unknown": [{"field": "diagnostics", "reason": reason}]}


def _diagnose(
    mr: dict[str, Any] | None,
    *,
    approvals: Any,
    discussions: Any,
    checks: Any,
    pipeline: Any,
    target: str,
    unavailable_fields: set[str] | None = None,
) -> dict[str, Any]:
    try:
        from . import mr_diagnostics
    except ImportError:
        return _fallback_diagnostics("unavailable")
    try:
        result = mr_diagnostics.diagnose(
            mr,
            approvals=approvals,
            discussions=discussions,
            checks=checks,
            pipeline=pipeline,
            target=target,
        )
    except Exception:
        return _fallback_diagnostics("unavailable")
    if not isinstance(result, dict):
        return _fallback_diagnostics("unavailable")
    issues = result.get("issues", [])
    unknown = result.get("unknown", [])
    if unavailable_fields and isinstance(unknown, list):
        unknown = [
            {"field": entry["field"], "reason": "unavailable"}
            if isinstance(entry, dict) and entry.get("field") in unavailable_fields and entry.get("reason") == "not_provided"
            else entry
            for entry in unknown
        ]
    return {
        "issues": issues if isinstance(issues, list) else [],
        "unknown": unknown if isinstance(unknown, list) else [],
    }


def _incomplete_reason(completeness: Any) -> str | None:
    if isinstance(completeness, dict) and completeness.get("comprehensive") is False:
        reasons = completeness.get("reasons")
        if isinstance(reasons, list) and reasons:
            return ",".join(str(r) for r in reasons)
        return "incomplete"
    return None


def collect(
    client: GitLabClient,
    target: str,
    mr: dict[str, Any] | None = None,
    *,
    approvals: Any = _UNSET,
    discussions: Any = _UNSET,
    discussions_completeness: dict[str, Any] | None = None,
    checks: Any = _UNSET,
    pipeline: Any = _UNSET,
    pipeline_completeness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect advisory diagnostics for an existing MR, failing soft on any error."""
    try:
        from . import mr_diagnostics  # noqa: F401
    except ImportError:
        return _fallback_diagnostics("unavailable")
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
        if approvals is _UNSET and sha:
            tasks["approvals"] = lambda: read_approvals(client, host, proj, iid, sha)
        if discussions is _UNSET:
            tasks["discussions"] = lambda: client.paginate(
                host, f"/projects/{proj}/merge_requests/{iid}/discussions"
            )
        if checks is _UNSET:
            tasks["checks"] = lambda: client.get(
                host, f"/projects/{proj}/merge_requests/{iid}/status_checks"
            )
        if pipeline is _UNSET:
            head_pipe = (mr_raw or {}).get("head_pipeline")
            if isinstance(head_pipe, dict):
                pipeline = head_pipe
            else:
                tasks["pipeline"] = lambda: client.paginate(
                    host, f"/projects/{proj}/merge_requests/{iid}/pipelines"
                )

        results: dict[str, Any] = {}
        if tasks:
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futures = {k: pool.submit(_safe_call, fn) for k, fn in tasks.items()}
                for k, fut in futures.items():
                    results[k] = _safe_call(fut.result)

        app_raw = results.get("approvals") if approvals is _UNSET else approvals
        if discussions is _UNSET:
            disc_res = results.get("discussions")
            if isinstance(disc_res, dict):
                disc_raw = disc_res.get("items")
                disc_comp = disc_res.get("completeness")
            else:
                disc_raw = disc_res
                disc_comp = None
        else:
            disc_raw = discussions
            disc_comp = discussions_completeness
        chk_raw = results.get("checks") if checks is _UNSET else checks
        if isinstance(chk_raw, dict) and isinstance(chk_raw.get("items"), list):
            chk_raw = chk_raw["items"]
        if pipeline is _UNSET:
            pipe_res = results.get("pipeline")
            if isinstance(pipe_res, dict) and "items" in pipe_res:
                pipe_raw = pipe_res.get("items")
                pipe_comp = pipe_res.get("completeness")
            else:
                pipe_raw = pipe_res
                pipe_comp = None
        else:
            pipe_raw = pipeline
            pipe_comp = pipeline_completeness
        pipeline_failed = "pipeline" in tasks and results.get("pipeline") is None
        if isinstance(pipe_raw, list):
            pipe_raw = pipe_raw[0] if pipe_raw and isinstance(pipe_raw[0], dict) else None

        unavailable_fields = {k for k in ("approvals", "discussions", "checks") if k in tasks and results.get(k) is None}

        diag = _diagnose(
            mr_raw,
            approvals=app_raw,
            discussions=disc_raw,
            checks=chk_raw,
            pipeline=pipe_raw,
            target=canonical,
            unavailable_fields=unavailable_fields,
        )
        disc_incomplete_reason = _incomplete_reason(disc_comp)
        if disc_incomplete_reason is not None:
            diag["unknown"].append({"field": "discussions", "reason": disc_incomplete_reason})
        pipe_incomplete_reason = _incomplete_reason(pipe_comp)
        if pipeline_failed or pipe_incomplete_reason is not None:
            diag["issues"] = [i for i in diag["issues"] if not (isinstance(i, dict) and i.get("code") == "ci_missing")]
            diag["unknown"].append(
                {"field": "pipeline", "reason": pipe_incomplete_reason if pipe_incomplete_reason is not None else "unavailable"}
            )
        if not sha and approvals is _UNSET:
            diag["unknown"].append({"field": "sha", "reason": "missing"})
        return diag
    except Exception:
        return _fallback_diagnostics("unavailable")
