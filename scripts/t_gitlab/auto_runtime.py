"""Lenovo-local control runtime for scheduled t-gitlab auto-merge.

The runtime owns one independent Windows scheduled task that runs a local
engine tick every five minutes through a single persistent TimeTrigger.
Control calls never use the signed LAN bridge; the scheduled action invokes
this module directly on Lenovo.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _scripts_dir = str(Path(__file__).resolve().parents[1])
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    __package__ = "t_gitlab"

try:
    from . import auto_scheduler
except ImportError:  # pragma: no cover - direct script bootstrap
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from t_gitlab import auto_scheduler  # type: ignore[no-redef]

try:
    from .auto_engine import tick
except ImportError:  # pragma: no cover - sibling module is merged in the feature branch
    tick = None  # type: ignore[assignment]
try:
    from .auto_provider import Provider
except ImportError:  # pragma: no cover
    Provider = None  # type: ignore[assignment]
try:
    from .auto_store import Store
except ImportError:  # pragma: no cover
    Store = None  # type: ignore[assignment]

from .auto_scheduler import (
    TASK_INTERVAL,
    TASK_NAME,
    TASK_OWNER,
    TASK_START as _TASK_START,
    TASK_VERSION as _TASK_VERSION,
)
from . import auto_feedback
from .auto_lock import mr_lock
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    TGitlabError,
    parse_mr_url,
)

SCHEMA_VERSION = "t-gitlab-auto-runtime/1"
STORE_FILENAME = "t-gitlab-auto.sqlite3"
_CONFIG_FIELDS = (
    "host",
    "project",
    "target_branch",
    "observe_only",
    "resolve_discussions",
)


def _error(code: str, message: str, *, exit_code: int = EXIT_INVALID, details: dict[str, Any] | None = None) -> TGitlabError:
    return TGitlabError(code, message, exit_code=exit_code, details=details or {})


def _payload(action: str, **extra: Any) -> dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "ok": True, "action": action, "exit_code": EXIT_OK, **extra}


def _error_payload(action: str, exc: TGitlabError) -> tuple[dict[str, Any], int]:
    payload = {
        "schema": SCHEMA_VERSION,
        "action": action,
        **exc.to_dict(),
    }
    return payload, int(exc.exit_code)


def default_store_path(params: dict[str, Any] | None = None) -> Path:
    values = params if isinstance(params, dict) else {}
    explicit = values.get("store_path") or values.get("db_path") or values.get("state_path") or values.get("path")
    if explicit:
        return Path(str(explicit))
    state_dir = values.get("state_dir")
    if state_dir:
        return Path(str(state_dir)) / STORE_FILENAME
    env_store = os.environ.get("T_GITLAB_AUTO_STORE") or os.environ.get("T_GITLAB_AUTO_DB")
    if env_store:
        return Path(env_store)
    env_dir = os.environ.get("T_GITLAB_STATE_DIR")
    if env_dir:
        return Path(env_dir) / STORE_FILENAME
    return Path.home() / ".config" / "task-runner" / STORE_FILENAME


def _open_store(params: dict[str, Any] | None = None):
    if Store is None:
        raise _error("store_unavailable", "Auto-merge store module is unavailable", exit_code=EXIT_BLOCKED)
    return Store(default_store_path(params))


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


# -- scheduler patch points (delegated to auto_scheduler) -------------------
def _schtasks_exe() -> str:
    return str(os.environ.get("T_GITLAB_AUTO_SCHTASKS") or "schtasks.exe")


def _run_schtasks(args: list[str]) -> Any:
    return auto_scheduler.run_schtasks(args, exe=_schtasks_exe(), runner=subprocess.run)


def _proc_text(proc: Any) -> str:
    return auto_scheduler.proc_text(proc)


def _xml_text(proc: Any) -> str:
    return auto_scheduler.xml_text(proc)


def _task_owned(xml_value: str) -> bool:
    return auto_scheduler.task_owned(xml_value)


def _task_matches(xml_value: str, desired_xml: str) -> bool:
    return _task_owned(xml_value) and auto_scheduler.task_matches(xml_value, desired_xml)


def _query_task() -> dict[str, Any]:
    return auto_scheduler.query_task(_run_schtasks)


def _task_user() -> str:
    return auto_scheduler.task_user()


def build_task_xml(store_path: Path | str | None = None) -> str:
    path = Path(store_path) if store_path is not None else default_store_path()
    return auto_scheduler.build_task_xml(
        path,
        script_path=Path(__file__).resolve(),
        python_exe=str(Path(sys.executable).resolve()),
        user=_task_user(),
    )


def _register_task(xml_value: str) -> None:
    auto_scheduler.register_task(xml_value, _run_schtasks)


def _remove_task() -> None:
    auto_scheduler.remove_task(_run_schtasks)


def _ensure_task(store_path: Path, state: dict[str, Any] | None = None, desired: str | None = None) -> bool:
    desired = build_task_xml(store_path) if desired is None else desired
    state = _query_task() if state is None else state
    if state.get("exists") and not state.get("owned"):
        raise _error(
            "task_ownership_conflict",
            "A scheduled task with the auto-merge name exists but is not owned by this runtime",
            exit_code=EXIT_INVALID,
            details={"task_name": TASK_NAME},
        )
    if state.get("exists") and _task_matches(state.get("xml", ""), desired):
        return False
    _register_task(desired)
    readback = _query_task()
    if not readback.get("exists") or not readback.get("owned") or not _task_matches(readback.get("xml", ""), desired):
        raise _error(
            "task_readback_mismatch",
            "Scheduled auto-merge task registration could not be verified",
            exit_code=EXIT_UNKNOWN,
            details={"task_name": TASK_NAME},
        )
    return True


def _disable_task() -> bool:
    state = _query_task()
    if not state.get("exists"):
        return False
    if not state.get("owned"):
        raise _error(
            "task_ownership_conflict",
            "Refusing to delete an unowned scheduled task with the auto-merge name",
            exit_code=EXIT_INVALID,
            details={"task_name": TASK_NAME},
        )
    _remove_task()
    readback = _query_task()
    if readback.get("exists"):
        raise _error(
            "task_removal_unverified",
            "Scheduled auto-merge task still exists after removal",
            exit_code=EXIT_UNKNOWN,
            details={"task_name": TASK_NAME},
        )
    return True


# -- control actions ---------------------------------------------------------
def _normalize_cfg(raw: Any) -> dict[str, Any]:
    return auto_feedback.public_config(raw)


def _enable(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    values = _enable_values(params)
    store_path = default_store_path(params)
    existing = _normalize_cfg(store.config())
    same_profile = (
        existing.get("enabled") is True
        and all(existing.get(key) == value for key, value in values.items())
        and isinstance(existing.get("user_id"), int)
        and not isinstance(existing.get("user_id"), bool)
    )
    # Query before resolving provider identity so a foreign task is refused
    # without any live GitLab call.
    desired_xml = build_task_xml(store_path)
    state = _query_task()
    if state.get("exists") and not state.get("owned"):
        raise _error(
            "task_ownership_conflict",
            "A scheduled task with the auto-merge name exists but is not owned by this runtime",
            exit_code=EXIT_INVALID,
            details={"task_name": TASK_NAME},
        )
    if same_profile:
        user_id = int(existing["user_id"])
    else:
        if Provider is None:
            raise _error("provider_unavailable", "Auto-merge provider module is unavailable", exit_code=EXIT_BLOCKED)
        provider = Provider()
        user_id = _provider_user_id(provider, values["host"])
        pinned = existing.get("user_id")
        if existing.get("enabled") is True and isinstance(pinned, int) and not isinstance(pinned, bool) and pinned != user_id:
            raise _error(
                "provider_identity_changed",
                "Provider GitLab user id changed while auto-merge is enabled",
                exit_code=EXIT_BLOCKED,
                details={"pinned_user_id": pinned, "current_user_id": user_id},
            )
    changed_task = _ensure_task(store_path, state=state, desired=desired_xml)
    updates = {**values, "enabled": True, "user_id": int(user_id)}
    store.configure(**updates)
    auto_feedback.reset_stale(store)
    config = _normalize_cfg(store.config())
    payload = _payload(
        "enable",
        config=config,
        enabled=True,
        user_id=int(user_id),
        task={"name": TASK_NAME, "owned": True, "changed": changed_task},
        changed=changed_task or not same_profile,
    )
    return payload, EXIT_OK


def _disable(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    # Persist the disabled gate first so a failed scheduler cleanup can never
    # leave the engine enabled.
    store.configure(enabled=False)
    removed = _disable_task()
    config = _normalize_cfg(store.config())
    payload = _payload(
        "disable",
        config=config,
        enabled=False,
        task={"name": TASK_NAME, "removed": removed},
        changed=removed,
    )
    return payload, EXIT_OK


def _status(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    raw = store.config()
    config = _normalize_cfg(raw)
    payload = _payload(
        "status",
        config=config,
        enabled=bool(config.get("enabled", False)),
        task={"name": TASK_NAME, "owner": TASK_OWNER},
        last_tick=auto_feedback.read_feedback(raw),
    )
    return payload, EXIT_OK


def _list(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    rows = list(store.rows() or [])
    shown, meta = auto_feedback.bound_rows(rows)
    return _payload("list", rows=shown, **meta), EXIT_OK


def _history(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    limit = params.get("limit", 50)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise _error("invalid_params", "History limit must be a positive integer", exit_code=EXIT_INVALID)
    events = list(store.history(limit=limit) or [])
    return _payload("history", history=events, events=events, count=len(events)), EXIT_OK


def _set_excluded(params: dict[str, Any], store: Any, excluded: bool) -> tuple[dict[str, Any], int]:
    raw_url = _str_param(params, "url")
    try:
        url = parse_mr_url(raw_url)["url"]
    except TGitlabError as exc:
        raise _error("invalid_params", exc.message, exit_code=EXIT_INVALID) from exc
    from .auto_store import ScopeChanged
    scope = store.scope() if hasattr(store, "scope") else None
    with mr_lock(url, manual=True) as locked:
        if not locked:
            raise _error(
                "mr_lock_unavailable",
                "Could not acquire the per-MR lock for exclusion control",
                exit_code=EXIT_BLOCKED,
            )
        try:
            if scope is not None:
                store.update(url, scope=scope, excluded=excluded)
                row = _normalize_cfg(store.get(url, scope=scope))
            else:
                store.update(url, excluded=excluded)
                row = _normalize_cfg(store.get(url))
        except ScopeChanged as exc:
            raise _error(
                "scope_changed",
                "Auto-merge configuration scope changed before exclusion update",
                exit_code=EXIT_BLOCKED,
            ) from exc
    action = "exclude" if excluded else "include"
    return _payload(action, url=url, excluded=excluded, row=row), EXIT_OK


def _unpause(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    raw_url = _str_param(params, "url")
    try:
        url = parse_mr_url(raw_url)["url"]
    except TGitlabError as exc:
        raise _error("invalid_params", exc.message, exit_code=EXIT_INVALID) from exc
    now = params.get("now")
    if now is None:
        stamp = int(time.time())
    elif isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise _error("invalid_params", "now must be epoch seconds", exit_code=EXIT_INVALID)
    else:
        stamp = int(now)
    from .auto_store import PauseResetRefused, ScopeChanged
    scope = store.scope() if hasattr(store, "scope") else None
    with mr_lock(url, manual=True) as locked:
        if not locked:
            raise _error(
                "mr_lock_unavailable",
                "Could not acquire the per-MR lock for manual unpause",
                exit_code=EXIT_BLOCKED,
            )
        try:
            before = store.get(url, scope=scope) if scope is not None else store.get(url)
            if scope is not None:
                row = store.reset_paused(url, stamp, scope=scope)
            else:
                row = store.reset_paused(url, stamp)
        except ScopeChanged as exc:
            raise _error(
                "scope_changed",
                "Auto-merge configuration scope changed before manual unpause",
                exit_code=EXIT_BLOCKED,
            ) from exc
        except PauseResetRefused as exc:
            raise _error(exc.code, exc.message, exit_code=EXIT_INVALID, details=exc.details) from exc
    previous_reason = before.get("paused_reason") if isinstance(before, dict) else None
    return _payload(
        "unpause",
        url=url,
        unpaused=True,
        previous_reason=previous_reason,
        row=_normalize_cfg(row),
    ), EXIT_OK


def _tick_payload(action: str, result: Any, **extra: Any) -> tuple[dict[str, Any], int]:
    if not isinstance(result, dict):
        raise _error("invalid_tick_result", "Auto-merge engine returned an invalid result", exit_code=EXIT_UNKNOWN)
    code = EXIT_OK
    raw_code = result.get("exit_code")
    if isinstance(raw_code, int) and not isinstance(raw_code, bool) and raw_code != EXIT_OK:
        code = raw_code
    if result.get("ok") is False and code == EXIT_OK:
        code = EXIT_BLOCKED
    payload = _payload(action, result=result, ticked=True, **extra)
    if code != EXIT_OK:
        payload["ok"] = False
        payload["exit_code"] = code
    return payload, code


def _sync(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    if tick is None:
        raise _error("engine_unavailable", "Auto-merge engine is unavailable", exit_code=EXIT_BLOCKED)
    if Provider is None:
        raise _error("provider_unavailable", "Auto-merge provider is unavailable", exit_code=EXIT_BLOCKED)
    now = params.get("now")
    if now is None:
        now = int(time.time())
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise _error("invalid_params", "now must be epoch seconds", exit_code=EXIT_INVALID)
    stamp = int(now)
    scope = store.scope() if hasattr(store, "scope") else None
    profile = auto_feedback.profile_fingerprint(store.config()) if hasattr(store, "config") else None
    try:
        result = tick(store, Provider(), stamp)
    except Exception as exc:
        auto_feedback.record_failure(store, exc, now=stamp, expected_scope=scope, expected_profile=profile)
        raise
    if not (isinstance(result, dict) and result.get("blocked") == "scope_changed"):
        auto_feedback.record_tick(
            store,
            result,
            now=stamp,
            expected_scope=result.get("scope", scope) if isinstance(result, dict) else scope,
            expected_profile=result.get("profile", profile) if isinstance(result, dict) else profile,
        )
    return _tick_payload("sync", result)


def tick_once(store_path: Path | str | None = None, now: int | None = None, provider: Any = None) -> dict[str, Any]:
    """Execute one local engine tick for the scheduled Windows task action."""
    if tick is None:
        raise _error("engine_unavailable", "Auto-merge engine is unavailable", exit_code=EXIT_BLOCKED)
    path = Path(store_path) if store_path is not None else default_store_path()
    store = _open_store({"store_path": str(path)})
    active_provider = provider if provider is not None else (Provider() if Provider is not None else None)
    if active_provider is None:
        raise _error("provider_unavailable", "Auto-merge provider is unavailable", exit_code=EXIT_BLOCKED)
    stamp = int(time.time() if now is None else now)
    scope = store.scope() if hasattr(store, "scope") else None
    profile = auto_feedback.profile_fingerprint(store.config()) if hasattr(store, "config") else None
    try:
        result = tick(store, active_provider, stamp)
    except Exception as exc:
        auto_feedback.record_failure(store, exc, now=stamp, expected_scope=scope, expected_profile=profile)
        raise
    if not (isinstance(result, dict) and result.get("blocked") == "scope_changed"):
        auto_feedback.record_tick(
            store,
            result,
            now=stamp,
            expected_scope=result.get("scope", scope) if isinstance(result, dict) else scope,
            expected_profile=result.get("profile", profile) if isinstance(result, dict) else profile,
        )
    payload, _ = _tick_payload("tick", result)
    return payload


def control(action: Any, params: Any = None) -> tuple[dict[str, Any], int]:
    """Dispatch one Lenovo-only auto-merge control action to (payload, exit_code)."""
    action_name = action.strip().lower() if isinstance(action, str) else "unknown"
    try:
        values = _require_mapping(params)
        if not isinstance(action, str) or not action.strip():
            raise _error("unknown_action", "Auto-merge action is required", exit_code=EXIT_INVALID)
        _require_lenovo(values)
        if action_name in ("enable", "disable", "sync"):
            store = _open_store(values)
            if action_name == "enable":
                return _enable(values, store)
            if action_name == "disable":
                return _disable(values, store)
            return _sync(values, store)
        if action_name == "status":
            return _status(values, _open_store(values))
        if action_name == "list":
            return _list(values, _open_store(values))
        if action_name == "history":
            return _history(values, _open_store(values))
        if action_name == "exclude":
            return _set_excluded(values, _open_store(values), True)
        if action_name == "include":
            return _set_excluded(values, _open_store(values), False)
        if action_name == "unpause":
            return _unpause(values, _open_store(values))
        raise _error("unknown_action", f"Unknown auto-merge action: {action}", exit_code=EXIT_INVALID)
    except TGitlabError as exc:
        return _error_payload(action_name, exc)
    except Exception as exc:  # keep the control boundary structured
        return _error_payload(action_name, _error("auto_runtime_error", str(exc) or exc.__class__.__name__, exit_code=EXIT_BLOCKED))


def _main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--tick" in args:
        db_path: str | None = None
        if "--db" in args:
            idx = args.index("--db")
            if idx + 1 < len(args):
                db_path = args[idx + 1]
        try:
            payload = tick_once(db_path)
            code = int(payload.get("exit_code", EXIT_OK))
        except TGitlabError as exc:
            payload, code = _error_payload("tick", exc)
        except Exception as exc:
            payload, code = _error_payload("tick", _error("auto_runtime_error", str(exc) or exc.__class__.__name__, exit_code=EXIT_BLOCKED))
        print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
        return code
    print(json.dumps({"schema": SCHEMA_VERSION, "ok": False, "error": {"code": "invalid_cli_args", "message": "Use --tick --db <store>"}}, ensure_ascii=True))
    return EXIT_INVALID


if __name__ == "__main__":
    raise SystemExit(_main())
