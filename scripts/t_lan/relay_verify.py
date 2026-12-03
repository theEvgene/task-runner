"""Relayed worker launch followed by signed queue verification."""
from __future__ import annotations
from typing import Any
from . import SCHEMA_VERSION
from .models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TLanError
from .state import StateStore

def relay_worker_verify(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    via_cfg: dict[str, Any],
    via_store: StateStore,
    op_id: str | None = None,
    plan: bool = False,
    dialect: str = "powershell",
) -> tuple[dict[str, Any], int]:
    """Launch worker on Lenovo via secondary relay (out-of-job-object), then prove target queue via canary."""
    from .worker_ops import run_canary
    from .relay import relay_worker_start

    target = cfg["target"]
    via_name = via_cfg["target"]
    launch_res, launch_rc = relay_worker_start(cfg=cfg, via_cfg=via_cfg, via_store=via_store, op_id=op_id, plan=plan)
    process_started = bool(launch_res.get("process_started"))

    if plan:
        canary_res, _ = run_canary(cfg=cfg, store=store, op_id=op_id, plan=True, dialect=dialect)
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "worker-verify",
                "target": target,
                "relayed": True,
                "via_target": via_name,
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
                "relayed": True,
                "via_target": via_name,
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
                "relayed": True,
                "via_target": via_name,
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
            "relayed": True,
            "via_target": via_name,
            "process_started": process_started,
            "queue_verified": verified,
            "launch": launch_res,
            "canary": canary_res,
            "next_actions": canary_res.get("next_actions", []),
        },
        EXIT_OK if verified else canary_rc,
    )
