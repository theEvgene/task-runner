"""Auto-merge CLI parameter validation and idempotent local control execution."""

from __future__ import annotations

import argparse
import re
from typing import Any

from . import SCHEMA_VERSION
from .auto_merge_spec import AUTO_MERGE_ACTIONS
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    parse_mr_url,
    redact_secrets,
    validate_branch,
    validate_host,
    validate_project_path,
)
from .state import StateStore, compute_op_request_digest, operation_matches_request

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|cookie|api[_-]?key|authorization|key_content)"
)


def _sanitize_result(value: Any, *, key_name: str | None = None) -> Any:
    """Recursively redact secrets from runtime payloads before storing or printing."""
    if key_name and _SENSITIVE_KEY_RE.search(key_name) and isinstance(value, str) and value:
        return "<redacted>"
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {str(key): _sanitize_result(item, key_name=str(key)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_result(item, key_name=key_name) for item in value]
    return value


def auto_merge_params(args: argparse.Namespace) -> dict[str, Any]:
    action = getattr(args, "action", None)
    if action not in AUTO_MERGE_ACTIONS:
        raise TGitlabError(
            "invalid_auto_merge_action",
            "auto-merge requires a positional action: " + " | ".join(AUTO_MERGE_ACTIONS),
            exit_code=EXIT_INVALID,
            hint="Example: t-gitlab auto-merge status",
        )
    values = {
        "host": getattr(args, "host", None),
        "project": getattr(args, "project", None),
        "target_branch": getattr(args, "target_branch", None),
        "url": getattr(args, "url", None),
        "limit": getattr(args, "limit", None),
        "observe_only": bool(getattr(args, "observe_only", False)),
        "resolve_discussions": bool(getattr(args, "resolve_discussions", False)),
    }
    allowed = {
        "enable": {"host", "project", "target_branch", "observe_only", "resolve_discussions"},
        "disable": set(),
        "status": set(),
        "list": set(),
        "history": {"limit"},
        "exclude": {"url"},
        "include": {"url"},
        "sync": set(),
        "unpause": {"url"},
    }[action]
    for key, value in values.items():
        if key not in allowed and not (value is None or value is False):
            raise TGitlabError(
                "unexpected_auto_merge_option",
                f"--{key.replace('_', '-')} is not valid for auto-merge {action}",
                exit_code=EXIT_INVALID,
                hint="Run `t-gitlab auto-merge --help` for action-specific options",
            )
    if action == "enable":
        if not (values["host"] or "").strip():
            raise TGitlabError("missing_host", "--host is required for auto-merge enable", exit_code=EXIT_INVALID)
        if not (values["project"] or "").strip():
            raise TGitlabError("missing_project", "--project is required for auto-merge enable", exit_code=EXIT_INVALID)
        out: dict[str, Any] = {
            "action": "enable",
            "host": validate_host(values["host"]),
            "project": validate_project_path(values["project"]),
            "observe_only": values["observe_only"],
            "resolve_discussions": values["resolve_discussions"],
        }
        if values["target_branch"] is not None:
            out["target_branch"] = validate_branch(values["target_branch"], "--target-branch")
        return out
    if action in ("exclude", "include", "unpause"):
        if not (values["url"] or "").strip():
            raise TGitlabError("missing_url", f"--url is required for auto-merge {action}", exit_code=EXIT_INVALID)
        return {"action": action, "url": parse_mr_url(values["url"])["url"]}
    if action == "history":
        out = {"action": "history"}
        limit = values["limit"]
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
                raise TGitlabError("invalid_limit", "--limit must be an integer 1-500", exit_code=EXIT_INVALID)
            out["limit"] = limit
        return out
    return {"action": action}


def execute_auto_merge(
    command: str,
    params: dict[str, Any],
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    """Run one local Lenovo control(action, params) call with op-id idempotency."""
    action = str(params.get("action") or "")
    control_params = {key: value for key, value in params.items() if key != "action"}
    digest = compute_op_request_digest(command, params)
    with store.operation_lock(op_id):
        existing = store.get_operation(op_id)
        if existing:
            if not operation_matches_request(existing, command, params):
                raise TGitlabError(
                    "op_id_request_mismatch",
                    f"--op-id {op_id} is already bound to a different request payload",
                    exit_code=EXIT_INVALID,
                    hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                )
            saved = existing.get("result")
            if isinstance(saved, dict):
                saved_code = existing.get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = (existing.get("result_summary") or {}).get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = saved.get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = EXIT_OK if existing.get("status") == "completed" else 1
                out = _sanitize_result(dict(saved))
                if existing.get("status") == "completed":
                    out["reconciled"] = True
                return out, saved_code
            if existing.get("status") in ("in_progress", "submitting", "unknown"):
                raise TGitlabError(
                    "auto_merge_recovery_required",
                    f"--op-id {op_id} auto-merge outcome is not confirmed; refusing a duplicate control call",
                    exit_code=EXIT_UNKNOWN,
                    hint=f"Run `t-gitlab status --op-id {op_id}`; the runtime owns idempotent recovery",
                )
            raise TGitlabError(
                "op_id_terminal_failure",
                f"--op-id {op_id} reached terminal state; use a fresh --op-id",
                exit_code=EXIT_UNKNOWN_MUTATION,
            )
        store.upsert_operation(
            op_id,
            {
                "command": command,
                "mode": mode,
                "params": params,
                "request_digest": digest,
                "status": "in_progress",
                "target": params.get("url") or params.get("host") or "",
            },
        )
        try:
            from . import auto_runtime
            raw, raw_code = auto_runtime.control(action, control_params)
        except Exception as exc:  # unexpected control boundary failure leaves outcome unknown
            failure = TGitlabError(
                "auto_runtime_error",
                f"Auto-merge runtime control failed unexpectedly: {str(exc) or exc.__class__.__name__}",
                exit_code=EXIT_UNKNOWN,
                hint=f"Run `t-gitlab status --op-id {op_id}`; the runtime owns idempotent recovery",
            )
            out = _sanitize_result({
                "schema": SCHEMA_VERSION,
                "command": "auto-merge",
                "action": action,
                **failure.to_dict(),
            })
            code = EXIT_UNKNOWN
            store.upsert_operation(
                op_id,
                {
                    "status": "unknown",
                    "exit_code": code,
                    "error_code": failure.code,
                    "result": out,
                    "result_summary": {"ok": False, "exit_code": code},
                    "original_could_run": True,
                },
            )
            return out, code
        code = int(raw_code)
        out = _sanitize_result(dict(raw) if isinstance(raw, dict) else {"value": raw})
        out.setdefault("schema", SCHEMA_VERSION)
        out.setdefault("command", "auto-merge")
        out.setdefault("action", action)
        out.setdefault("ok", code == EXIT_OK)
        next_status = "completed" if code == EXIT_OK else ("unknown" if code in (EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION) else "blocked")
        store.upsert_operation(
            op_id,
            {
                "status": next_status,
                "exit_code": code,
                "result": out,
                "result_summary": {"ok": out.get("ok"), "exit_code": code},
                "original_could_run": False if code == EXIT_OK else True,
            },
        )
        return out, code
