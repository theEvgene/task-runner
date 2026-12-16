"""Lenovo-local control runtime for scheduled t-gitlab auto-merge.

The runtime owns one independent Windows scheduled task that runs a local
engine tick every five minutes.  Control calls never use the signed LAN
bridge; the scheduled action invokes this module directly on Lenovo.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _scripts_dir = str(Path(__file__).resolve().parents[1])
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    __package__ = "t_gitlab"

try:
    from .auto_engine import tick
except ImportError:  # pragma: no cover - sibling module is merged in the feature branch
    tick = None  # type: ignore[assignment]
try:
    from .auto_lock import mr_lock
except ImportError:  # pragma: no cover
    mr_lock = None  # type: ignore[assignment]
try:
    from .auto_provider import Provider
except ImportError:  # pragma: no cover
    Provider = None  # type: ignore[assignment]
try:
    from .auto_store import Store
except ImportError:  # pragma: no cover
    Store = None  # type: ignore[assignment]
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
TASK_NAME = "t-gitlab-auto-merge"
TASK_OWNER = "t-gitlab-auto-merge-runtime/1"
TASK_INTERVAL = "PT5M"
_TASK_VERSION = "1.4"
_TASK_START = "2026-01-01T00:00:00"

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


def _schtasks_exe() -> str:
    return str(os.environ.get("T_GITLAB_AUTO_SCHTASKS") or "schtasks.exe")


def _proc_text(proc: Any) -> str:
    out = getattr(proc, "stdout", "") or ""
    err = getattr(proc, "stderr", "") or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return f"{out}\n{err}".strip()


def _run_schtasks(args: list[str]) -> Any:
    try:
        return subprocess.run(
            [_schtasks_exe(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _error("scheduler_unavailable", f"Windows Task Scheduler call failed: {exc}", exit_code=EXIT_BLOCKED) from exc


def _xml_text(proc: Any) -> str:
    out = getattr(proc, "stdout", "") or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    return str(out)


def _task_owned(xml_text: str) -> bool:
    if not isinstance(xml_text, str) or not xml_text.strip():
        return False
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return False
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        if local in ("Author", "Description") and TASK_OWNER in (node.text or ""):
            return True
    return False


def _canonical(node: ET.Element) -> Any:
    attrs = tuple(sorted((k.rsplit("}", 1)[-1], v) for k, v in node.attrib.items()))
    children = tuple(_canonical(child) for child in list(node))
    text = (node.text or "").strip()
    return (node.tag.rsplit("}", 1)[-1], attrs, text, children)


def _find_text(root: ET.Element, local_name: str) -> str | None:
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] == local_name:
            return (node.text or "").strip()
    return None


def _task_matches(xml_text: str, desired_xml: str) -> bool:
    try:
        existing_root = ET.fromstring(xml_text)
        desired_root = ET.fromstring(desired_xml)
    except (ET.ParseError, TypeError):
        return False
    if _canonical(existing_root) == _canonical(desired_root):
        return True
    if not _task_owned(xml_text):
        return False
    for name in ("Command", "Arguments", "WorkingDirectory", "Interval"):
        if _find_text(existing_root, name) != _find_text(desired_root, name):
            return False
    return True


def _query_task() -> dict[str, Any]:
    proc = _run_schtasks(["/Query", "/TN", TASK_NAME, "/XML"])
    rc = getattr(proc, "returncode", 1)
    if rc == 0:
        xml_text = _xml_text(proc)
        return {"exists": True, "owned": _task_owned(xml_text), "xml": xml_text}
    text = _proc_text(proc).lower()
    not_found_markers = (
        "cannot find", "not find", "does not exist", "no such", "not exist",
        "не удал", "не удаёт", "не существ", "не найден",
    )
    if rc == 1 and (not text or any(marker in text for marker in not_found_markers)):
        return {"exists": False, "owned": False, "xml": ""}
    raise _error(
        "scheduler_query_failed",
        "Could not verify the scheduled auto-merge task state",
        exit_code=EXIT_BLOCKED,
        details={"returncode": rc, "output": _proc_text(proc)[:300]},
    )


def _task_user() -> str:
    import getpass

    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME") or "SYSTEM"


def build_task_xml(store_path: Path | str | None = None) -> str:
    """Return the owned, reboot-persistent 5-minute task definition."""
    db_path = Path(store_path) if store_path is not None else default_store_path()
    script = Path(__file__).resolve()
    root = script.parents[2]
    python_exe = str(Path(sys.executable).resolve())
    arguments = f'"{script}" --tick --db "{db_path}"'
    user = _task_user()

    def esc(value: str) -> str:
        return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace('"', "&quot;"))

    trigger = (
        f"<LogonTrigger><Enabled>true</Enabled><StartBoundary>{_TASK_START}</StartBoundary>"
        f"<Repetition><Interval>{TASK_INTERVAL}</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>"
        "</LogonTrigger>"
        f"<BootTrigger><Enabled>true</Enabled><StartBoundary>{_TASK_START}</StartBoundary>"
        f"<Repetition><Interval>{TASK_INTERVAL}</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>"
        "</BootTrigger>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Task version="{_TASK_VERSION}" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<RegistrationInfo>"
        f"<Author>{TASK_OWNER}</Author>"
        f"<Description>{TASK_OWNER}: one independent Lenovo-local auto-merge tick every 5 minutes</Description>"
        f"<URI>\\{TASK_NAME}</URI>"
        "</RegistrationInfo>"
        f"<Triggers>{trigger}</Triggers>"
        "<Principals><Principal id=\"Author\">"
        f"<UserId>{esc(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>"
        "</Principal></Principals>"
        "<Settings>"
        "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        "<AllowHardTerminate>true</AllowHardTerminate>"
        "<StartWhenAvailable>true</StartWhenAvailable>"
        "<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>"
        "<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>"
        "<AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>false</Hidden>"
        "<RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun>"
        "<ExecutionTimeLimit>PT10M</ExecutionTimeLimit><Priority>7</Priority>"
        "<RestartOnFailure><Interval>PT5M</Interval><Count>3</Count></RestartOnFailure>"
        "</Settings>"
        "<Actions Context=\"Author\"><Exec>"
        f"<Command>{esc(python_exe)}</Command><Arguments>{esc(arguments)}</Arguments>"
        f"<WorkingDirectory>{esc(str(root))}</WorkingDirectory>"
        "</Exec></Actions></Task>\n"
    )


def _register_task(xml_text: str) -> None:
    fd, name = tempfile.mkstemp(prefix=".t-gitlab-auto-task-", suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(xml_text)
        proc = _run_schtasks(["/Create", "/TN", TASK_NAME, "/XML", name, "/F"])
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    if getattr(proc, "returncode", 1) != 0:
        raise _error(
            "scheduler_register_failed",
            "Could not register the scheduled auto-merge task",
            exit_code=EXIT_BLOCKED,
            details={"output": _proc_text(proc)[:300]},
        )


def _remove_task() -> None:
    proc = _run_schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    if getattr(proc, "returncode", 1) != 0:
        text = _proc_text(proc).lower()
        if any(marker in text for marker in ("cannot find", "not exist", "no such", "не удал", "не существ", "не найден")):
            return
        raise _error(
            "scheduler_delete_failed",
            "Could not remove the scheduled auto-merge task",
            exit_code=EXIT_BLOCKED,
            details={"output": _proc_text(proc)[:300]},
        )


def _ensure_task(store_path: Path, state: dict[str, Any] | None = None, desired: str | None = None) -> bool:
    desired = build_task_xml(store_path) if desired is None else desired
    state = _query_task() if state is None else state
    if state["exists"] and not state["owned"]:
        raise _error(
            "task_ownership_conflict",
            "A scheduled task with the auto-merge name exists but is not owned by this runtime",
            exit_code=EXIT_INVALID,
            details={"task_name": TASK_NAME},
        )
    if state["exists"] and _task_matches(state["xml"], desired):
        return False
    _register_task(desired)
    readback = _query_task()
    if not readback["exists"] or not readback["owned"] or not _task_matches(readback["xml"], desired):
        raise _error(
            "task_readback_mismatch",
            "Scheduled auto-merge task registration could not be verified",
            exit_code=EXIT_UNKNOWN,
            details={"task_name": TASK_NAME},
        )
    return True


def _disable_task() -> bool:
    state = _query_task()
    if not state["exists"]:
        return False
    if not state["owned"]:
        raise _error(
            "task_ownership_conflict",
            "Refusing to delete an unowned scheduled task with the auto-merge name",
            exit_code=EXIT_INVALID,
            details={"task_name": TASK_NAME},
        )
    _remove_task()
    readback = _query_task()
    if readback["exists"]:
        raise _error(
            "task_removal_unverified",
            "Scheduled auto-merge task still exists after removal",
            exit_code=EXIT_UNKNOWN,
            details={"task_name": TASK_NAME},
        )
    return True


def _normalize_cfg(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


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
    if state["exists"] and not state["owned"]:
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
    configured = store.configure(**updates)
    config = _normalize_cfg(configured) or _normalize_cfg(store.config())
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
    config = _normalize_cfg(store.config())
    payload = _payload(
        "status",
        config=config,
        enabled=bool(config.get("enabled", False)),
        task={"name": TASK_NAME, "owner": TASK_OWNER},
    )
    return payload, EXIT_OK


def _list(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    rows = list(store.rows() or [])
    return _payload("list", rows=rows, count=len(rows)), EXIT_OK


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
    store.update(url, excluded=excluded)
    row = _normalize_cfg(store.get(url))
    action = "exclude" if excluded else "include"
    return _payload(action, url=url, excluded=excluded, row=row), EXIT_OK


def _sync(params: dict[str, Any], store: Any) -> tuple[dict[str, Any], int]:
    if tick is None:
        raise _error("engine_unavailable", "Auto-merge engine is unavailable", exit_code=EXIT_BLOCKED)
    if Provider is None:
        raise _error("provider_unavailable", "Auto-merge provider is unavailable", exit_code=EXIT_BLOCKED)
    now = params.get("now")
    if now is None:
        now = int(time.time())
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise _error("invalid_params", "now must be epoch seconds", exit_code=EXIT_INVALID)
    result = tick(store, Provider(), int(now))
    code = EXIT_OK
    if isinstance(result, dict):
        raw_code = result.get("exit_code")
        if isinstance(raw_code, int) and not isinstance(raw_code, bool) and raw_code != EXIT_OK:
            code = raw_code
        if result.get("ok") is False and code == EXIT_OK:
            code = EXIT_BLOCKED
    payload = _payload("sync", result=result, ticked=True)
    if code != EXIT_OK:
        payload["ok"] = False
        payload["exit_code"] = code
    return payload, code


def tick_once(store_path: Path | str | None = None, now: int | None = None, provider: Any = None) -> dict[str, Any]:
    """Execute one local engine tick for the scheduled Windows task action."""
    if tick is None:
        raise _error("engine_unavailable", "Auto-merge engine is unavailable", exit_code=EXIT_BLOCKED)
    path = Path(store_path) if store_path is not None else default_store_path()
    store = _open_store({"store_path": str(path)})
    active_provider = provider if provider is not None else (Provider() if Provider is not None else None)
    if active_provider is None:
        raise _error("provider_unavailable", "Auto-merge provider is unavailable", exit_code=EXIT_BLOCKED)
    result = tick(store, active_provider, int(time.time() if now is None else now))
    payload = _payload("tick", result=result, ticked=True)
    if isinstance(result, dict) and isinstance(result.get("exit_code"), int):
        payload["exit_code"] = int(result["exit_code"])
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
        except TGitlabError as exc:
            payload, code = _error_payload("tick", exc)
        else:
            code = int(payload.get("exit_code", EXIT_OK))
        print(__import__("json").dumps(payload, ensure_ascii=True, separators=(",", ":")))
        return code
    print(__import__("json").dumps({"schema": SCHEMA_VERSION, "ok": False, "error": {"code": "invalid_cli_args", "message": "Use --tick --db <store>"}}, ensure_ascii=True))
    return EXIT_INVALID


if __name__ == "__main__":
    raise SystemExit(_main())
