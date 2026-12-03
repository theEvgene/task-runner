"""Canonical worker launch and bound signed canary verification (AC5)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from ._foundation import shell_cmd, worker_launch, worker_reasons
from .bridge_ops import run_short_job
from .config import has_local_pid_authority
from .models import EXIT_FAILED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TLanError, build_next_actions
from .state import StateStore, generate_op_id


def _load_and_verify_worker_cfg(cfg: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    raw_path = cfg.get("worker_config")
    if not raw_path:
        raise TLanError(
            "worker_config_missing",
            f"Target {cfg['target']!r} requires --worker-config (or worker_config in target config) to start worker",
            exit_code=EXIT_INVALID,
            hint="Pass --worker-config <lenovo-launch-config.json> bound to this target's queueDir and keyFile",
        )
    wpath = Path(str(raw_path))
    if not wpath.is_file():
        raise TLanError("worker_config_missing", f"Worker config file not found: {wpath}", exit_code=EXIT_INVALID)
    try:
        wcfg = json.loads(wpath.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TLanError("worker_config_invalid", f"Cannot read worker config {wpath}: {exc}", exit_code=EXIT_INVALID) from exc
    if not isinstance(wcfg, dict):
        raise TLanError("worker_config_invalid", "Worker config must be a JSON object", exit_code=EXIT_INVALID)

    # Enforce strict target-to-worker binding so recovery/launch cannot touch another queue.
    for field, cfg_key in (("queueDir", "queue_dir"), ("keyFile", "key_file")):
        if field in wcfg:
            w_norm = os.path.normcase(os.path.abspath(str(Path(str(wcfg[field])).resolve())))
            t_norm = os.path.normcase(os.path.abspath(str(Path(str(cfg[cfg_key])).resolve())))
            if w_norm != t_norm:
                raise TLanError(
                    "target_mismatch",
                    f"Worker config {field} belongs to a different queue/key than target {cfg['target']!r}",
                    exit_code=EXIT_INVALID,
                )
    return wpath, wcfg


def start_target_worker(*, cfg: dict[str, Any], plan: bool = False) -> tuple[dict[str, Any], int]:
    """Start or adopt target worker via canonical lenovo_worker/launch.py on Lenovo host only."""
    target = cfg["target"]
    if not has_local_pid_authority(cfg):
        raise TLanError(
            "host_authority_refused",
            (
                f"Direct worker-start/worker-verify for target {target!r} must run on execution host "
                f"{cfg.get('execution_host')!r}, not caller host {cfg.get('caller_host')!r}"
            ),
            exit_code=EXIT_INVALID,
            hint="Pass `--via <secondary>` to relay worker launch to Lenovo via an out-of-job-object host launcher, then verify with canary",
            details={
                "target": target,
                "caller_host": cfg.get("caller_host"),
                "execution_host": cfg.get("execution_host"),
                "process_started": False,
                "queue_verified": False,
            },
            next_actions=build_next_actions(
                [
                    {
                        "kind": "worker-verify-via",
                        "command": f"t-lan worker-verify --target {target} --via <secondary>",
                        "reason": "Relay worker launch through healthy secondary to Lenovo out-of-job-object launcher, then run bound signed canary",
                        "args": {"target": target},
                    }
                ]
            ),
        )
    wpath, wcfg = _load_and_verify_worker_cfg(cfg)

    if plan:
        missing = [k for k in ("queueDir", "sharedDir", "keyFile", "trashDir", "stateDir") if not str(wcfg.get(k) or "").strip()]
        if missing:
            raise TLanError("worker_config_invalid", f"Worker config missing required fields: {', '.join(missing)}", exit_code=EXIT_INVALID)
        queue = worker_launch._abs(str(wcfg["queueDir"]), "queueDir")
        shared = worker_launch._abs(str(wcfg["sharedDir"]), "sharedDir")
        trash = worker_launch._abs(str(wcfg["trashDir"]), "trashDir")
        state = worker_launch._abs(str(wcfg["stateDir"]), "stateDir")
        try:
            worker_launch._check_layout(queue, shared, trash, state)
        except worker_reasons.Refusal as exc:
            raise TLanError("worker_launch_refused", str(exc), exit_code=EXIT_INVALID) from exc
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "worker-start",
                "target": target,
                "scope": "worker-launch",
                "process_started": False,
                "job_outcome": "not-evaluated",
                "queue_verified": False,
                "worker_config": str(wpath),
                "next_actions": [],
            },
            EXIT_OK,
        )

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = worker_launch.main(["--config", str(wpath)])

    raw_out = out_buf.getvalue().strip()
    try:
        launch_receipt = json.loads(raw_out) if raw_out else {}
    except json.JSONDecodeError:
        launch_receipt = {"raw": raw_out[:300]}

    started = bool(rc == 0 and isinstance(launch_receipt, dict) and launch_receipt.get("outcome") == "ready")
    exit_code = EXIT_OK if started else EXIT_INVALID
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": started,
            "exit_code": exit_code,
            "command": "worker-start",
            "target": target,
            "scope": "worker-launch",
            "process_started": started,
            "job_outcome": "not-evaluated",
            "queue_verified": False,
            "roles": launch_receipt.get("roles", []) if isinstance(launch_receipt, dict) else [],
            "launch_receipt": launch_receipt,
            "next_actions": build_next_actions(
                [
                    {
                        "kind": "canary",
                        "command": f"t-lan canary --target {target}",
                        "reason": "Launch only confirms process state; run bound signed canary to prove queue execution",
                        "args": {"target": target},
                    }
                ]
                if started
                else []
            ),
        },
        exit_code,
    )


def run_canary(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
    plan: bool = False,
    dialect: str = "powershell",
) -> tuple[dict[str, Any], int]:
    """Submit a bound signed canary job and prove target queue accepts and executes it."""
    target = cfg["target"]
    clean_op_id = op_id or generate_op_id("canary")
    nonce = hashlib.sha256(f"t-lan-canary:{target}:{clean_op_id}".encode("utf-8")).hexdigest()[:16]
    marker = f"T_LAN_CANARY:{target}:{nonce}"
    if cfg.get("lenovo_python"):
        argv = [str(cfg["lenovo_python"]), "-X", "utf8", "-c", f"print('{marker}')"]
    elif dialect == "cmd":
        argv = ["cmd.exe", "/c", "echo", marker]
    else:
        argv = ["Write-Output", marker]

    try:
        canary_cmd = shell_cmd.build_for_transport(argv, dialect)
    except shell_cmd.ShellDialectError as exc:
        raise TLanError("canary_command_failed", f"Cannot render canary command: {exc}", exit_code=EXIT_INVALID) from exc

    if plan:
        receipt, rc = run_short_job(
            cfg=cfg,
            store=store,
            params={"command": canary_cmd, "dialect": dialect, "timeout": min(30, int(cfg["job_timeout"]))},
            op_id=clean_op_id,
            plan=True,
            command_label="canary",
        )
        receipt.update({"canary_marker": marker, "queue_verified": False, "process_started": None})
        return receipt, rc

    try:
        receipt, rc = run_short_job(
            cfg=cfg,
            store=store,
            params={"command": canary_cmd, "dialect": dialect, "timeout": min(30, int(cfg["job_timeout"]))},
            op_id=clean_op_id,
            plan=False,
            command_label="canary",
        )
    except TLanError as exc:
        raise TLanError(
            "canary_unverified",
            f"Signed canary failed to prove queue execution on {target!r}: {exc.message}",
            exit_code=exc.exit_code,
            hint=exc.hint,
            details={**(exc.details or {}), "queue_verified": False, "canary_verified": False, "canary_marker": marker},
            next_actions=exc.next_actions,
        ) from exc

    stdout_lines = [ln.strip() for ln in str(receipt["result"].get("stdout_preview") or "").splitlines() if ln.strip()]
    marker_found = marker in stdout_lines
    queue_verified = bool(rc == EXIT_OK and receipt.get("mac_verified") and marker_found)
    final_rc = EXIT_OK if queue_verified else EXIT_FAILED
    receipt.update(
        {
            "ok": queue_verified,
            "exit_code": final_rc,
            "command": "canary",
            "canary_marker": marker,
            "canary_verified": queue_verified,
            "queue_verified": queue_verified,
            "marker_observed": marker_found,
        }
    )
    return receipt, final_rc


def verify_worker_and_queue(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
    plan: bool = False,
    dialect: str = "powershell",
) -> tuple[dict[str, Any], int]:
    """Start worker and prove queue execution via signed canary while keeping both states explicit."""
    target = cfg["target"]
    launch_res, launch_rc = start_target_worker(cfg=cfg, plan=plan)
    process_started = bool(launch_res.get("process_started"))

    if plan:
        canary_res, canary_rc = run_canary(cfg=cfg, store=store, op_id=op_id, plan=True, dialect=dialect)
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "worker-verify",
                "target": target,
                "process_started": False,
                "queue_verified": False,
                "launch": launch_res,
                "canary": canary_res,
                "next_actions": [],
            },
            EXIT_OK,
        )

    if not process_started:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": launch_rc or EXIT_INVALID,
                "command": "worker-verify",
                "target": target,
                "process_started": False,
                "queue_verified": False,
                "launch": launch_res,
                "canary": None,
                "next_actions": launch_res.get("next_actions", []),
            },
            launch_rc or EXIT_INVALID,
        )

    try:
        canary_res, canary_rc = run_canary(cfg=cfg, store=store, op_id=op_id, plan=False, dialect=dialect)
    except TLanError as exc:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": exc.exit_code or EXIT_UNKNOWN,
                "command": "worker-verify",
                "target": target,
                "process_started": True,
                "queue_verified": False,
                "launch": launch_res,
                "canary": {"ok": False, "error": exc.to_dict()["error"], "queue_verified": False},
                "next_actions": exc.next_actions,
            },
            exc.exit_code or EXIT_UNKNOWN,
        )

    verified = bool(canary_res.get("queue_verified"))
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": process_started and verified,
            "exit_code": EXIT_OK if verified else canary_rc,
            "command": "worker-verify",
            "target": target,
            "process_started": process_started,
            "queue_verified": verified,
            "launch": launch_res,
            "canary": canary_res,
            "next_actions": canary_res.get("next_actions", []),
        },
        EXIT_OK if verified else canary_rc,
    )
