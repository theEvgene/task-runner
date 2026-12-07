"""Target configuration and multi-queue isolation loader for t-lan."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from . import BRIDGE_CONFIG_SCHEMA, TARGETS_CONFIG_SCHEMA
from ._foundation import bridge
from .models import EXIT_INVALID, TLanError, validate_target_name


def default_config_path() -> Path:
    env_cfg = os.environ.get("T_LAN_CONFIG")
    if env_cfg:
        return Path(env_cfg)
    targets_cfg = Path.home() / ".config" / "task-runner" / "lan-targets.json"
    if targets_cfg.is_file():
        return targets_cfg
    return Path.home() / ".config" / "task-runner" / "lan-bridge.json"


def _read_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise TLanError(
            "config_missing",
            f"LAN config file not found: {path}",
            log_reason="config_file_not_found",
            exit_code=EXIT_INVALID,
            hint="Pass --config <path> or --queue/--key-file/--lenovo-checkout, or configure ~/.config/task-runner/lan-bridge.json",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TLanError("config_invalid", f"Cannot read config {path}: {exc}", exit_code=EXIT_INVALID) from exc
    if not isinstance(raw, dict):
        raise TLanError("config_invalid", f"Expected JSON object in {path}", exit_code=EXIT_INVALID)
    schema = raw.get("schema")
    if schema and schema not in (BRIDGE_CONFIG_SCHEMA, TARGETS_CONFIG_SCHEMA):
        raise TLanError("config_invalid", f"Unsupported config schema {schema!r} in {path}", exit_code=EXIT_INVALID)
    return raw


def _validate_timings(wait_raw: Any, poll_raw: Any, timeout_raw: Any) -> tuple[float, float, int]:
    if isinstance(wait_raw, bool) or isinstance(poll_raw, bool):
        raise TLanError("invalid_timing", "--wait and --poll must be positive finite numbers", exit_code=EXIT_INVALID)
    try:
        wait_val = float(wait_raw)
        poll_val = float(poll_raw)
    except (TypeError, ValueError) as exc:
        raise TLanError("invalid_timing", f"Invalid --wait/--poll timing: {exc}", exit_code=EXIT_INVALID) from exc
    if not math.isfinite(wait_val) or wait_val <= 0 or not math.isfinite(poll_val) or poll_val <= 0:
        raise TLanError("invalid_timing", "--wait and --poll must be positive finite numbers", exit_code=EXIT_INVALID)
    if poll_val > wait_val:
        raise TLanError("invalid_timing", "--poll cannot exceed --wait", exit_code=EXIT_INVALID)
    if isinstance(timeout_raw, bool):
        raise TLanError(
            "packed_operation_refused",
            "--job-timeout must be an integer in 1..600s; split long work into short jobs",
            exit_code=EXIT_INVALID,
        )
    try:
        job_to = int(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise TLanError("invalid_timeout", f"Invalid --job-timeout: {exc}", exit_code=EXIT_INVALID) from exc
    if job_to < 1 or job_to > bridge.MAX_EXECUTION_TIMEOUT_SECONDS:
        raise TLanError(
            "packed_operation_refused",
            f"--job-timeout={job_to} exceeds single-job cap ({bridge.MAX_EXECUTION_TIMEOUT_SECONDS}s); split long work into multiple short jobs or a `t-lan pipeline`",
            exit_code=EXIT_INVALID,
            hint=f"Split work into steps of <= {bridge.MAX_EXECUTION_TIMEOUT_SECONDS}s each",
        )
    return wait_val, poll_val, job_to


def has_local_pid_authority(cfg: dict[str, Any]) -> bool:
    """True only when the caller host owns the target's execution PID table."""
    authority = cfg.get("caller_pid_authority")
    return bool(
        authority
        and cfg.get("caller_host") == cfg.get("execution_host")
        and authority == cfg.get("pid_authority")
    )


def _normalize_target_block(
    target_name: str,
    block: dict[str, Any],
    ov: dict[str, Any],
    *,
    raw_root: dict[str, Any] | None = None,
    require_worker_checkout: bool = False,
) -> dict[str, Any]:
    wait_val, poll_val, job_to = _validate_timings(
        ov.get("wait") if "wait" in ov else block.get("wait_seconds", 60.0),
        ov.get("poll") if "poll" in ov else block.get("poll_seconds", 2.0),
        ov.get("job_timeout") if "job_timeout" in ov else block.get("job_timeout_seconds", 120),
    )
    max_out_raw = ov.get("max_output") if "max_output" in ov else block.get("max_output_bytes", 65536)
    if isinstance(max_out_raw, bool):
        raise TLanError("invalid_max_output", "Boolean max output is invalid", exit_code=EXIT_INVALID)
    try:
        max_output = bridge.validate_max_output_bytes(int(max_out_raw))
    except (TypeError, ValueError) as exc:
        raise TLanError("invalid_max_output", f"Invalid --max-output: {exc}", exit_code=EXIT_INVALID) from exc

    queue_dir = ov.get("queue") or block.get("queue_dir") or block.get("queueDir")
    key_file = ov.get("key_file") or block.get("key_file") or block.get("keyFile")
    key_format = ov.get("key_format") or block.get("key_format") or block.get("keyFormat") or "raw"
    lenovo_checkout = (
        ov.get("expected_cwd")
        or ov.get("lenovo_checkout")
        or block.get("expected_cwd")
        or block.get("lenovo_checkout")
        or block.get("workerCwd")
    )
    lenovo_python = ov.get("lenovo_python") or block.get("lenovo_python") or block.get("python")
    shared_dell = ov.get("shared_dell_dir") or block.get("shared_dell_dir")
    shared_lenovo = ov.get("shared_lenovo_dir") or block.get("shared_lenovo_dir") or block.get("sharedDir")
    worker_config = ov.get("worker_config") or block.get("worker_config")
    worker_state_dir = block.get("worker_state_dir") or block.get("stateDir")
    if not worker_state_dir and worker_config:
        try:
            wraw = json.loads(Path(str(worker_config)).read_text(encoding="utf-8-sig"))
            if isinstance(wraw, dict) and wraw.get("stateDir"):
                worker_state_dir = str(wraw["stateDir"])
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

    root_map = raw_root or {}
    caller_host = (os.environ.get("T_LAN_HOST_ROLE") or "dell").strip() or "dell"
    execution_host = str(
        ov.get("execution_host")
        or block.get("execution_host")
        or block.get("worker_host")
        or "lenovo"
    ).strip() or "lenovo"
    caller_pid_authority = (os.environ.get("T_LAN_PID_AUTHORITY") or "").strip() or None
    pid_authority = str(
        ov.get("pid_authority")
        or block.get("pid_authority")
        or execution_host
    ).strip() or execution_host

    host_launcher = block.get("host_launcher")
    if host_launcher is not None and not isinstance(host_launcher, dict):
        raise TLanError("config_invalid", f"Target {target_name!r} host_launcher must be a JSON object", exit_code=EXIT_INVALID)
    if host_launcher is None and block.get("launcher_task"):
        host_launcher = {"mode": "scheduled_task", "task_name": str(block["launcher_task"])}

    lenovo_targets_config = block.get("lenovo_targets_config") or root_map.get("lenovo_targets_config")

    missing = [name for name, val in (("queue_dir", queue_dir), ("key_file", key_file)) if not str(val or "").strip()]
    if require_worker_checkout and not str(lenovo_checkout or "").strip():
        missing.append("lenovo_checkout")
    if missing:
        raise TLanError(
            "config_missing",
            f"Missing configuration for target {target_name!r}: {', '.join(missing)}",
            log_reason="required_queue_settings_missing",
            exit_code=EXIT_INVALID,
            hint="Supply --queue/--key-file/--lenovo-checkout or declare the target in config JSON",
        )
    for name, value in (("queue_dir", queue_dir), ("key_file", key_file)):
        if not Path(str(value)).is_absolute():
            raise TLanError("config_invalid", f"{name} must be an absolute path on the invoking host", exit_code=EXIT_INVALID)
    if key_format not in ("raw", "base64"):
        raise TLanError("config_invalid", f"key_format must be raw or base64 (got {key_format!r})", exit_code=EXIT_INVALID)

    return {
        "target": target_name,
        "queue_dir": str(queue_dir),
        "key_file": str(key_file),
        "key_format": str(key_format),
        "lenovo_checkout": str(lenovo_checkout) if lenovo_checkout else "",
        "lenovo_python": str(lenovo_python) if lenovo_python else "",
        "shared_dell_dir": str(shared_dell) if shared_dell else None,
        "shared_lenovo_dir": str(shared_lenovo) if shared_lenovo else None,
        "worker_config": str(worker_config) if worker_config else None,
        "worker_state_dir": str(worker_state_dir) if worker_state_dir else None,
        "lenovo_targets_config": str(lenovo_targets_config) if lenovo_targets_config else None,
        "lenovo_queue_dir": str(block["lenovo_queue_dir"]) if block.get("lenovo_queue_dir") else None,
        "lenovo_key_file": str(block["lenovo_key_file"]) if block.get("lenovo_key_file") else None,
        "lenovo_key_format": str(block.get("lenovo_key_format") or key_format),
        "lenovo_worker_config": str(block["lenovo_worker_config"]) if block.get("lenovo_worker_config") else (str(worker_config) if worker_config else None),
        "lenovo_worker_state_dir": str(block["lenovo_worker_state_dir"]) if block.get("lenovo_worker_state_dir") else (str(worker_state_dir) if worker_state_dir else None),
        "host_launcher": dict(host_launcher) if isinstance(host_launcher, dict) else None,
        "caller_host": caller_host,
        "execution_host": execution_host,
        "caller_pid_authority": caller_pid_authority,
        "pid_authority": pid_authority,
        "state_dir": str(ov.get("state_dir") or block.get("state_dir") or "") or None,
        "wait": wait_val,
        "poll": poll_val,
        "job_timeout": job_to,
        "max_output": max_output,
    }


def _select_target_block(
    raw: dict[str, Any], target_arg: str | None, *, require_declared_target: bool = False,
) -> tuple[str, dict[str, Any]]:
    targets = raw.get("targets")
    if isinstance(targets, dict):
        chosen = validate_target_name(target_arg) if target_arg else (
            str(raw.get("default_target") or (next(iter(targets)) if len(targets) == 1 else "default"))
        )
        if chosen not in targets or not isinstance(targets[chosen], dict):
            raise TLanError(
                "target_not_found",
                f"Configured target {chosen!r} not found (available: {', '.join(sorted(targets))})",
                exit_code=EXIT_INVALID,
                hint="Pass `--target <name>` matching one of the configured targets",
            )
        return validate_target_name(chosen) if require_declared_target else chosen, targets[chosen]
    if require_declared_target and not raw.get("target"):
        raise TLanError(
            "target_not_found", "A named target must be declared in the configuration",
            exit_code=EXIT_INVALID,
        )
    chosen = validate_target_name(target_arg) if target_arg else validate_target_name(str(raw.get("target") or "default"))
    if target_arg and raw.get("target") and str(raw["target"]) != chosen:
        raise TLanError(
            "target_not_found",
            f"Config defines only target {raw['target']!r}, not {chosen!r}",
            exit_code=EXIT_INVALID,
        )
    return chosen, raw


def resolve_target_config(
    *,
    config_path: str | Path | None = None,
    target: str | None = None,
    overrides: dict[str, Any] | None = None,
    require_worker_checkout: bool = False,
    require_declared_target: bool = False,
) -> dict[str, Any]:
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    has_direct = bool(str(ov.get("queue") or "").strip() and str(ov.get("key_file") or "").strip())
    cfg_path = Path(config_path) if config_path else default_config_path()

    if require_declared_target or config_path or (not has_direct and cfg_path.is_file()):
        raw = _read_config_file(cfg_path)
        chosen, block = _select_target_block(raw, target, require_declared_target=require_declared_target)
        return _normalize_target_block(chosen, block, ov, raw_root=raw, require_worker_checkout=require_worker_checkout)

    chosen = validate_target_name(target or "default")
    return _normalize_target_block(chosen, {}, ov, require_worker_checkout=require_worker_checkout)


def list_targets_config(
    *,
    config_path: str | Path | None = None,
    target: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    has_direct = bool(str(ov.get("queue") or "").strip() and str(ov.get("key_file") or "").strip())
    cfg_path = Path(config_path) if config_path else default_config_path()
    if has_direct and not config_path:
        return [resolve_target_config(target=target, overrides=overrides)]

    raw = _read_config_file(cfg_path)
    targets = raw.get("targets")
    if isinstance(targets, dict):
        if target:
            chosen, block = _select_target_block(raw, target)
            return [_normalize_target_block(chosen, block, ov, raw_root=raw)]
        out: list[dict[str, Any]] = []
        for name in sorted(targets):
            block = targets[name]
            if not isinstance(block, dict):
                raise TLanError("config_invalid", f"Target {name!r} entry must be an object", exit_code=EXIT_INVALID)
            out.append(_normalize_target_block(validate_target_name(name), block, ov, raw_root=raw))
        return out

    chosen, block = _select_target_block(raw, target)
    return [_normalize_target_block(chosen, block, ov, raw_root=raw)]


def load_target_key(cfg: dict[str, Any]) -> bytes:
    """Load target 32-byte HMAC key using canonical bridge checks; never leak key bytes."""
    try:
        key = bridge.load_key(cfg["key_file"], cfg["key_format"], cfg["queue_dir"])
    except (bridge.BridgeError, bridge.ProtocolError, bridge.FileQueueError, OSError, ValueError) as exc:
        raise TLanError(
            "key_unusable",
            f"Target {cfg['target']!r} HMAC key unusable: {exc}",
            exit_code=EXIT_INVALID,
            hint="Place the 32-byte key outside the queue, shared folder, and repo checkout",
        ) from exc
    key_resolved = Path(cfg["key_file"]).resolve()
    for label, raw_root in (("shared_dell_dir", cfg.get("shared_dell_dir")), ("shared_lenovo_dir", cfg.get("shared_lenovo_dir"))):
        if raw_root:
            try:
                key_resolved.relative_to(Path(str(raw_root)).resolve())
                raise TLanError(
                    "key_misplaced",
                    f"Target {cfg['target']!r} key cannot live inside {label}",
                    exit_code=EXIT_INVALID,
                    hint="Move the key outside queue, share, and checkout",
                )
            except ValueError:
                pass
    return key
