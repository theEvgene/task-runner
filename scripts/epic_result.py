"""Bounded result handling for the signed one-job epic reader.

Kept separate from ``scripts/epic_read.py`` so both files stay within the
repository file token guard while preserving ``epic_read``'s result API.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_lan._foundation import bridge_wait  # noqa: E402
from t_lan.models import (  # noqa: E402
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNKNOWN,
    build_next_actions,
)

SCHEMA = "epic-read/1"
COMMAND_LABEL = "epic-read"


def _resume_command(*, job_id: str, epic: str | None, target: str, config: str | None) -> str:
    parts = ["python", "scripts/epic_read.py", "--job-id", job_id]
    if epic:
        parts.extend(["--epic", epic])
    if config:
        parts.extend(["--config", config])
    if target:
        parts.extend(["--target", target])
    return " ".join(parts)


def _resume_action(*, job_id: str, epic: str | None, target: str, config: str | None) -> dict[str, Any]:
    return {
        "kind": "resume",
        "command": _resume_command(job_id=job_id, epic=epic, target=target, config=config),
        "reason": "Continue reading the SAME signed job_id without resubmitting",
        "args": {"job_id": job_id, "epic": epic, "target": target},
    }


def _terminal_action(*, kind: str, job_id: str, epic: str | None, target: str, config: str | None, reason: str) -> dict[str, Any]:
    if kind == "read_result":
        return {
            "kind": "read_result",
            "command": _resume_command(job_id=job_id, epic=epic, target=target, config=config),
            "reason": reason,
            "args": {"job_id": job_id, "epic": epic, "target": target},
        }
    return {
        "kind": "new_job",
        "command": f"python scripts/epic_read.py --epic {epic or '<KEY>'}",
        "reason": reason,
        "args": {"epic": epic, "target": target},
    }


def _parse_worker_output(payload: dict[str, Any], max_output_bytes: int) -> dict[str, Any]:
    raw_stdout = payload.get("stdout")
    stdout = raw_stdout if isinstance(raw_stdout, str) else ""
    byte_len = len(stdout.encode("utf-8", errors="replace"))
    info: dict[str, Any] = {
        "parsed": None,
        "summary": None,
        "details": None,
        "meta": None,
        "stdout_bytes": byte_len,
        "oversize": byte_len > max_output_bytes or len(stdout) > max_output_bytes,
        "parse_error": None,
    }
    if info["oversize"]:
        info["parse_error"] = "worker stdout exceeds configured max_output_bytes"
        return info
    if not stdout.strip():
        info["parse_error"] = "worker stdout is empty"
        return info
    try:
        parsed = json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        info["parse_error"] = "worker stdout is not valid JSON"
        return info
    if not isinstance(parsed, dict):
        info["parse_error"] = "worker stdout JSON is not an object"
        return info
    info["parsed"] = parsed
    info["summary"] = parsed.get("summary")
    info["details"] = parsed.get("details")
    meta = {key: value for key, value in parsed.items() if key not in ("summary", "details")}
    info["meta"] = meta or None
    return info


def _worker_flag(value: Any) -> bool:
    """Treat true, positive counts, and non-empty lists/dicts/strings as asserted."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, (list, tuple, dict)):
        return len(value) > 0
    if isinstance(value, str):
        return bool(value.strip())
    return False


_PARTIAL_KEYS = (
    "partial_failure",
    "partial_failures",
    "failed_sections",
    "partial",
    "incomplete",
    "degraded",
)
_LIMIT_KEYS = (
    "limit_exceeded",
    "limits_exceeded",
    "truncated",
    "details_truncated",
    "output_truncated",
    "archive_truncated",
)
_PARTIAL_STATUSES = ("partial", "partial_failure", "partial-success", "incomplete")
_LIMIT_STATUSES = ("limit_exceeded", "truncated", "too_large")
_LIMIT_ERROR_TOKENS = ("limit_exceeded", "output_limit_exceeded", "too_large", "truncated")


def _worker_flags(parsed: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Return (worker_failed, limit_exceeded, partial_failure) from worker JSON.

    Understands the live ``epic_batch_lib.cli`` shape (top-level ``ok``,
    ``failures``/``truncations`` and nested ``summary.complete``/
    ``summary.partial_failures``/``summary.truncated``) as well as legacy
    top-level boolean flags.
    """
    if not isinstance(parsed, dict):
        return False, False, False
    summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {}
    status = str(parsed.get("status") or "").strip().lower()
    summary_status = str(summary.get("status") or "").strip().lower()
    error = parsed.get("error")
    error_token = str(error.get("code") if isinstance(error, dict) else error or "").strip().lower()
    summary_error = summary.get("error")
    summary_error_token = str(
        summary_error.get("code") if isinstance(summary_error, dict) else summary_error or ""
    ).strip().lower()
    has_data = parsed.get("summary") is not None or parsed.get("details") is not None

    explicit_partial = (
        any(_worker_flag(parsed.get(name)) or _worker_flag(summary.get(name)) for name in _PARTIAL_KEYS)
        or _worker_flag(parsed.get("failures"))
        or _worker_flag(summary.get("failures"))
        or status in _PARTIAL_STATUSES
        or summary_status in _PARTIAL_STATUSES
    )
    incomplete = parsed.get("complete") is False or summary.get("complete") is False
    limit = (
        any(_worker_flag(parsed.get(name)) or _worker_flag(summary.get(name)) for name in _LIMIT_KEYS)
        or _worker_flag(parsed.get("truncations"))
        or _worker_flag(summary.get("truncations"))
        or status in _LIMIT_STATUSES
        or summary_status in _LIMIT_STATUSES
        or error_token in _LIMIT_ERROR_TOKENS
        or summary_error_token in _LIMIT_ERROR_TOKENS
    )
    partial = explicit_partial or (incomplete and not limit) or (
        parsed.get("ok") is False and has_data and not limit
    )
    worker_failed = (
        parsed.get("ok") is False
        or explicit_partial
        or incomplete
        or limit
        or error is not None
        or summary_error is not None
    )
    return worker_failed, limit, partial


def _worker_error_text(parsed: dict[str, Any] | None) -> str | None:
    if not isinstance(parsed, dict):
        return None
    sources: list[Any] = [parsed]
    if isinstance(parsed.get("summary"), dict):
        sources.append(parsed["summary"])
    for source in sources:
        if not isinstance(source, dict):
            continue
        err = source.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip()
            message = str(err.get("message") or "").strip()
            if code and message:
                return f"{code}: {message}"
            if code or message:
                return code or message
        elif isinstance(err, str) and err.strip():
            return err.strip()
    return None


def _is_verified_incomplete_batch_error(
    payload: dict[str, Any],
    parsed: dict[str, Any] | None,
    *,
    oversize: bool = False,
) -> bool:
    """Narrowly recognize the real Lenovo worker's incomplete epic-batch result.

    The worker seals nonzero exits as ``status=error``; the ``epic-batch/1``
    CLI uses exit 6 when its bounded result is incomplete (partial failures or
    truncation). Only that verified, typed envelope is eligible; it can never
    be classified as success. When the local read budget is smaller than the
    worker output (for example a resume with a lower ``--max-output``), the
    verified envelope still proves the incomplete exit while the oversized
    stdout must not be parsed or trusted as content.
    """
    if payload.get("status") != "error" or payload.get("timed_out"):
        return False
    if payload.get("output_truncated"):
        return False
    code = payload.get("exit_code")
    if isinstance(code, bool) or code != 6:
        return False
    if payload.get("termination") != "exit":
        return False
    process_code = payload.get("process_exit_code")
    if process_code is not None and (isinstance(process_code, bool) or process_code != 6):
        return False
    if not isinstance(parsed, dict):
        return oversize
    if parsed.get("schema") != "epic-batch/1":
        return False
    return parsed.get("ok") is False and isinstance(parsed.get("summary"), dict)


def _exit_for_classification(classification: dict[str, Any], payload: dict[str, Any]) -> int:
    outcome = classification.get("outcome")
    if outcome == "success":
        return EXIT_OK
    if outcome in ("worker_failure", "worker_timeout", "truncated"):
        return EXIT_FAILED
    if payload.get("status") == "error":
        term = payload.get("termination")
        code = payload.get("exit_code")
        if term != "unknown" and isinstance(code, int) and not isinstance(code, bool):
            return EXIT_FAILED
    if outcome == "unknown_status":
        return EXIT_UNKNOWN
    return EXIT_FAILED


def build_result(
    *,
    payload: dict[str, Any],
    cfg: dict[str, Any],
    job_id: str,
    epic: str | None,
    resumed: bool,
    config: str | None,
) -> tuple[dict[str, Any], int]:
    target = str(cfg["target"])
    max_output = int(cfg["max_output"])
    base_classification = dict(bridge_wait.classify_result(payload))
    lan_status = bridge_wait.status_from_result(payload)
    parsed_info = _parse_worker_output(payload, max_output)
    parsed = parsed_info["parsed"]
    worker_failed, worker_limit, partial = _worker_flags(parsed)
    transport_truncated = bool(payload.get("output_truncated"))

    outcome = str(base_classification.get("outcome") or "unknown_status")
    error_code: str | None = None
    detail: str | None = None
    hint: str | None = None
    limit_exceeded = transport_truncated or parsed_info["oversize"] or worker_limit
    partial_failure = partial
    exit_code = _exit_for_classification(base_classification, payload)

    if outcome == "success":
        if parsed_info["oversize"]:
            outcome = "limit_exceeded"
            error_code = "epic_limit_exceeded"
            detail = "Verified worker output exceeds configured max_output_bytes"
            hint = "Request a bounded archive/summary from the worker or raise --max-output (<= 262144), then use a NEW job id"
            exit_code = EXIT_FAILED
        elif parsed is None:
            outcome = "unknown_receipt"
            error_code = "epic_invalid_result"
            detail = parsed_info["parse_error"] or "Worker stdout is not a usable JSON object"
            hint = "Inspect the verified worker result; never treat unparsable output as success"
            exit_code = EXIT_FAILED
        elif worker_limit:
            outcome = "limit_exceeded"
            error_code = "epic_limit_exceeded"
            detail = "Worker reported a size/detail limit was exceeded; result is incomplete"
            hint = "Use addressable detail references or request a larger/archive output with a NEW job id"
            exit_code = EXIT_FAILED
        elif worker_failed or partial_failure:
            if partial_failure:
                outcome = "partial_failure"
                error_code = "epic_partial_failure"
                detail = "Worker reported partial failure; bounded summary/details are preserved"
            else:
                outcome = "worker_failure"
                error_code = "epic_worker_failure"
                detail = "Worker reported failure in its JSON result"
            hint = "Inspect summary/details and the failed section, then use a NEW job id after correcting the cause"
            exit_code = EXIT_FAILED
        else:
            exit_code = EXIT_OK
    else:
        if transport_truncated:
            limit_exceeded = True
            error_code = "epic_limit_exceeded"
            detail = "Verified worker envelope reports output truncated (limit exceeded)"
            hint = "Use a bounded summary/archive or retry with a larger --max-output using a NEW job id"
        elif outcome == "worker_timeout":
            error_code = "worker_timeout"
            detail = "Worker reported its own execution timeout"
            hint = "Use a NEW job id only after reducing work or raising the bounded job timeout"
        elif outcome == "worker_failure":
            if parsed_info["oversize"]:
                outcome = "limit_exceeded"
                error_code = "epic_limit_exceeded"
                detail = "Verified worker output exceeds configured max_output_bytes"
                hint = "Request a bounded archive/summary from the worker or raise --max-output (<= 262144), then use a NEW job id"
            elif parsed is not None and worker_limit:
                outcome = "limit_exceeded"
                error_code = "epic_limit_exceeded"
                detail = "Worker exited nonzero and reported a size/detail limit was exceeded; verified bounded summary/details are preserved"
                hint = "Use addressable detail references or request a larger/archive output with a NEW job id"
            elif parsed is not None and partial_failure:
                outcome = "partial_failure"
                error_code = "epic_partial_failure"
                detail = "Worker exited nonzero and reported partial failure; verified bounded summary/details are preserved"
                hint = "Inspect summary/details and the failed section, then use a NEW job id after correcting the cause"
            else:
                error_code = "epic_worker_failure"
                detail = "Worker exited nonzero or returned terminal failure"
                worker_error = _worker_error_text(parsed)
                if worker_error:
                    detail = f"{detail} ({worker_error})"
                hint = "Inspect the verified failure before any NEW job id"
        elif outcome == "unknown_status" and _is_verified_incomplete_batch_error(
            payload, parsed, oversize=parsed_info["oversize"]
        ):
            if worker_limit or parsed_info["oversize"]:
                outcome = "limit_exceeded"
                limit_exceeded = True
                error_code = "epic_limit_exceeded"
                if parsed_info["oversize"]:
                    detail = "Verified incomplete epic-batch result exceeded configured max_output_bytes; oversized output was not parsed or trusted"
                    hint = "Request a bounded archive/summary from the worker or raise --max-output (<= 262144), then use a NEW job id"
                else:
                    detail = "Verified incomplete epic-batch result exceeded a size/detail limit; bounded summary/details are preserved"
                    hint = "Use addressable detail references or request a larger/archive output with a NEW job id"
            elif worker_failed or partial_failure:
                partial_failure = bool(partial)
                if partial_failure:
                    outcome = "partial_failure"
                    error_code = "epic_partial_failure"
                    detail = "Verified incomplete epic-batch result reported partial failure; bounded summary/details are preserved"
                    hint = "Inspect summary/details and the failed section, then use a NEW job id after correcting the cause"
                else:
                    outcome = "worker_failure"
                    error_code = "epic_worker_failure"
                    detail = "Verified incomplete epic-batch result reported failure; bounded summary/details are preserved"
                    hint = "Inspect the verified failure before any NEW job id"
            else:
                outcome = "worker_failure"
                error_code = "epic_worker_failure"
                detail = "Verified incomplete epic-batch result reported failure; bounded summary/details are preserved"
                hint = "Inspect the verified failure before any NEW job id"
        elif outcome == "unknown_status":
            # The signed envelope is verified, but an unrecognized status means
            # its worker body cannot be trusted to assert partial/limit flags
            # or expose summary/details as trusted result data.
            error_code = "worker_status_unknown"
            detail = "Verified envelope carries an unrecognized worker status"
            hint = "Inspect the original worker result; do not treat as success"
            partial_failure = False
            limit_exceeded = False
            parsed_info.update({"summary": None, "details": None, "meta": None})
        else:
            error_code = "epic_worker_failure"
            detail = str(base_classification.get("detail") or "Worker result is not a success")
        if parsed_info["parse_error"] and parsed is None:
            detail = f"{detail}; {parsed_info['parse_error']}"
        exit_code = _exit_for_classification(base_classification, payload)
        if exit_code == EXIT_OK:
            exit_code = EXIT_FAILED

    final_classification = dict(base_classification)
    if outcome != base_classification.get("outcome"):
        final_classification.update(
            {
                "outcome": outcome,
                "detail": detail or str(base_classification.get("detail") or ""),
                "action": hint or str(base_classification.get("action") or ""),
            }
        )
    ok = outcome == "success" and exit_code == EXIT_OK
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "ok": ok,
        "exit_code": exit_code,
        "command": COMMAND_LABEL,
        "epic": epic,
        "target": target,
        "job_id": job_id,
        "resumed": resumed,
        "mac_verified": True,
        "summary": parsed_info["summary"],
        "details": parsed_info["details"],
        "partial_failure": bool(partial_failure),
        "limit_exceeded": bool(limit_exceeded),
        "stdout_bytes": parsed_info["stdout_bytes"],
        "max_output_bytes": max_output,
        "classification": final_classification,
        "lan_job_status": lan_status,
        "next_actions": [],
    }
    if parsed_info["meta"] is not None:
        result["worker_meta"] = parsed_info["meta"]
    if not ok:
        result["error"] = {
            "code": error_code or "epic_worker_failure",
            "message": detail or "Epic read did not complete successfully",
            "hint": hint,
            "details": {
                "target": target,
                "job_id": job_id,
                "epic": epic,
                "partial_failure": bool(partial_failure),
                "limit_exceeded": bool(limit_exceeded),
                "stdout_bytes": parsed_info["stdout_bytes"],
                "max_output_bytes": max_output,
                "classification": final_classification,
            },
        }
        reason = hint or "Inspect the verified terminal result without blindly resubmitting"
        actions = [_terminal_action(kind="read_result", job_id=job_id, epic=epic, target=target, config=config, reason=reason)]
        if outcome in ("partial_failure", "worker_failure", "limit_exceeded", "unknown_receipt", "worker_timeout", "unknown_status"):
            actions.append(
                _terminal_action(
                    kind="new_job",
                    job_id=job_id,
                    epic=epic,
                    target=target,
                    config=config,
                    reason="Start a NEW job id only after addressing the verified failure",
                )
            )
        result["next_actions"] = build_next_actions(actions)
    return result, exit_code
