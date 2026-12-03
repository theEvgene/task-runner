"""Single named/default queue configuration and key custody loader for t-lan."""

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
            f"--job-timeout={job_to} exceeds single-job cap ({bridge.MAX_EXECUTION_TIMEOUT_SECONDS}s); split long work into multiple short `t-lan run` calls",
            exit_code=EXIT_INVALID,
            hint=f"Split work into steps of <= {bridge.MAX_EXECUTION_TIMEOUT_SECONDS}s each",
        )
    return wait_val, poll_val, job_to


def _normalize_target_block(
    target_name: str,
    block: dict[str, Any],
    ov: dict[str, Any],
) -> dict[str, Any]:
    wait_val, poll_val, job_to = _validate_timings(
        ov.get("wait") if "wait" in ov else block.get("wait_seconds", block.get("wait", 60.0)),
        ov.get("poll") if "poll" in ov else block.get("poll_seconds", block.get("poll", 2.0)),
        ov.get("job_timeout") if "job_timeout" in ov else block.get("job_timeout_seconds", block.get("job_timeout", 120)),
    )
    max_out_raw = ov.get("max_output") if "max_output" in ov else block.get("max_output_bytes", block.get("max_output", 65536))
    if isinstance(max_out_raw, bool):
        raise TLanError("invalid_max_output", "Invalid --max-output: boolean not allowed", exit_code=EXIT_INVALID)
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
    shared_dell = ov.get("shared_dell_dir") or block.get("shared_dell_dir")
    shared_lenovo = ov.get("shared_lenovo_dir") or block.get("shared_lenovo_dir") or block.get("sharedDir")

    missing = [name for name, val in (("queue_dir", queue_dir), ("key_file", key_file)) if not str(val or "").strip()]
    if missing:
        raise TLanError(
            "config_missing",
            f"Missing configuration for queue {target_name!r}: {', '.join(missing)}",
            log_reason="required_queue_settings_missing",
            exit_code=EXIT_INVALID,
            hint="Supply --queue/--key-file/--lenovo-checkout or declare the queue in config JSON",
        )
    for name, value in (("queue_dir", queue_dir), ("key_file", key_file)):
        if not Path(str(value)).is_absolute():
            raise TLanError(
                "config_invalid",
                f"{name} must be an absolute path on the invoking host",
                exit_code=EXIT_INVALID,
            )
    if key_format not in ("raw", "base64"):
        raise TLanError("config_invalid", f"key_format must be raw or base64 (got {key_format!r})", exit_code=EXIT_INVALID)

    return {
        "target": target_name,
        "queue_dir": str(queue_dir),
        "key_file": str(key_file),
        "key_format": str(key_format),
        "lenovo_checkout": str(lenovo_checkout) if lenovo_checkout else "",
        "shared_dell_dir": str(shared_dell) if shared_dell else None,
        "shared_lenovo_dir": str(shared_lenovo) if shared_lenovo else None,
        "state_dir": str(ov.get("state_dir") or block.get("state_dir") or "") or None,
        "wait": wait_val,
        "poll": poll_val,
        "job_timeout": job_to,
        "max_output": max_output,
    }


def _select_target_block(raw: dict[str, Any], target_arg: str | None) -> tuple[str, dict[str, Any]]:
    targets = raw.get("targets")
    if isinstance(targets, dict):
        chosen = validate_target_name(target_arg) if target_arg else validate_target_name(
            str(raw.get("default_target") or (next(iter(targets)) if len(targets) == 1 else "default"))
        )
        if chosen not in targets or not isinstance(targets[chosen], dict):
            raise TLanError(
                "target_not_found",
                f"Configured queue {chosen!r} not found (available: {', '.join(sorted(targets))})",
                exit_code=EXIT_INVALID,
                hint="Pass `--target <name>` matching the configured queue",
            )
        return chosen, targets[chosen]
    chosen = validate_target_name(target_arg) if target_arg else validate_target_name(str(raw.get("target") or "default"))
    if target_arg and raw.get("target") and str(raw["target"]) != chosen:
        raise TLanError(
            "target_not_found",
            f"Config defines only queue {raw['target']!r}, not {chosen!r}",
            exit_code=EXIT_INVALID,
        )
    return chosen, raw


def resolve_target_config(
    *,
    config_path: str | Path | None = None,
    target: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    has_direct = bool(str(ov.get("queue") or "").strip() and str(ov.get("key_file") or "").strip())
    cfg_path = Path(config_path) if config_path else default_config_path()

    if config_path or (not has_direct and cfg_path.is_file()):
        raw = _read_config_file(cfg_path)
        chosen, block = _select_target_block(raw, target)
        return _normalize_target_block(chosen, block, ov)

    chosen = validate_target_name(target or "default")
    return _normalize_target_block(chosen, {}, ov)


def load_target_key(cfg: dict[str, Any]) -> bytes:
    """Load 32-byte HMAC key using canonical bridge checks; never leak key bytes."""
    try:
        key = bridge.load_key(cfg["key_file"], cfg["key_format"], cfg["queue_dir"])
    except (bridge.BridgeError, bridge.ProtocolError, bridge.FileQueueError, OSError, ValueError) as exc:
        raise TLanError(
            "key_unusable",
            f"Queue {cfg['target']!r} HMAC key unusable: {exc}",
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
                    f"Queue {cfg['target']!r} key cannot live inside {label}",
                    exit_code=EXIT_INVALID,
                    hint="Move the key outside queue, share, and checkout",
                )
            except ValueError:
                pass
    return key
