"""Pure parameter parsing, host/config validation, and normalized error helpers for auto_runtime."""
from __future__ import annotations

import os
import sys
from typing import Any

from . import auto_feedback
from .models import EXIT_BLOCKED, EXIT_INVALID, TGitlabError


def _error(code: str, message: str, *, exit_code: int = EXIT_INVALID, details: dict[str, Any] | None = None) -> TGitlabError:
    return TGitlabError(code, message, exit_code=exit_code, details=details or {})


def _require_lenovo(params: dict[str, Any]) -> None:
    mode = params.get("mode")
    if isinstance(mode, str) and mode.strip().lower() not in ("lenovo", "lenovo-local", "local"):
        raise _error("lenovo_only", "Auto-merge control is available on Lenovo only", exit_code=EXIT_INVALID)
    if os.name != "nt" or sys.platform != "win32":
        raise _error("lenovo_only", "Auto-merge control requires the Lenovo Windows host", exit_code=EXIT_INVALID)


def _require_mapping(params: Any) -> dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise _error("invalid_params", "Control parameters must be an object", exit_code=EXIT_INVALID)
    return params


def _str_param(params: dict[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _error("invalid_params", f"Missing or invalid parameter: {name}", exit_code=EXIT_INVALID)
    return value.strip()


def _bool_param(params: dict[str, Any], name: str) -> bool:
    if name not in params or params.get(name) is None:
        return False
    value = params[name]
    if not isinstance(value, bool):
        raise _error("invalid_params", f"Parameter {name} must be a boolean", exit_code=EXIT_INVALID)
    return value


def _enable_values(params: dict[str, Any]) -> dict[str, Any]:
    host = _str_param(params, "host")
    project = _str_param(params, "project")
    if params.get("target_branch") is None:
        target_branch = "main"
    else:
        target_branch = _str_param(params, "target_branch")
    if any(token in host for token in ("://", " ", "\t", "\r", "\n")) or "/" in host:
        raise _error("invalid_params", "host must be a bare GitLab hostname", exit_code=EXIT_INVALID)
    if any(token in project for token in (" ", "\t", "\r", "\n")) or "--" in project:
        raise _error("invalid_params", "project must be a GitLab project path", exit_code=EXIT_INVALID)
    if any(token in target_branch for token in (" ", "\t", "\r", "\n")):
        raise _error("invalid_params", "target_branch is invalid", exit_code=EXIT_INVALID)
    return {
        "host": host,
        "project": project,
        "target_branch": target_branch,
        "observe_only": _bool_param(params, "observe_only"),
        "resolve_discussions": _bool_param(params, "resolve_discussions"),
    }


def _provider_user_id(provider: Any, host: str) -> int:
    method = getattr(provider, "user_id", None)
    if not callable(method):
        raise _error("provider_invalid", "Provider does not expose user_id", exit_code=EXIT_BLOCKED)
    try:
        value = method(host)
    except TypeError:
        value = method()
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _error("provider_identity_invalid", "Provider returned an invalid GitLab user id", exit_code=EXIT_BLOCKED)
    return value


def _normalize_cfg(raw: Any) -> dict[str, Any]:
    return auto_feedback.public_config(raw)
