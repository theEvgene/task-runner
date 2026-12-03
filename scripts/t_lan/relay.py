"""Explicit Dell->Secondary->Lenovo signed relay for host-local diagnose, recovery, and out-of-Job-Object worker launch."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from typing import Any

from . import SCHEMA_VERSION
from ._foundation import bridge, bridge_wait
from .bridge_ops import _build_receipt_from_payload, _check_cross_target_op, run_short_job
from .config import load_target_key
from .diagnostics import diagnose_one_target
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNKNOWN,
    TLanError,
    build_next_actions,
    validate_job_id,
)
from .state import StateStore, generate_op_id


def _norm(val: str | None) -> str | None:
    if not val:
        return None
    return os.path.normcase(os.path.abspath(str(Path(val).resolve())))


def validate_via_pair(cfg: dict[str, Any], via_cfg: dict[str, Any]) -> None:
    """Enforce that --via is a distinct, strictly isolated healthy relay target."""
    t_name = cfg["target"]
    v_name = via_cfg["target"]
    if t_name == v_name:
        raise TLanError(
            "via_target_invalid",
            f"--via {v_name!r} must name a different healthy secondary target, not target {t_name!r} itself",
            exit_code=EXIT_INVALID,
        )
    for field in ("queue_dir", "key_file", "worker_state_dir"):
        a = _norm(cfg.get(field))
        b = _norm(via_cfg.get(field))
        if a and b and a == b:
            raise TLanError(
                "isolation_conflict",
                f"Target {t_name!r} and --via {v_name!r} share {field}; relay requires isolated queues and state",
                exit_code=EXIT_INVALID,
            )


def _derive_relay_op_id(base_op_id: str | None, action: str, target: str) -> str:
    if base_op_id:
        digest = hashlib.sha256(f"{base_op_id}:{action}:{target}".encode("utf-8")).hexdigest()[:12]
        return f"{base_op_id[:32]}-via-{digest}"
    return generate_op_id("via")


def _build_host_local_argv(
    cfg: dict[str, Any],
    via_cfg: dict[str, Any],
    action: str,
    extra: list[str] | None = None,
) -> list[str]:
    checkout = str(via_cfg.get("lenovo_checkout") or "")
    py_exe = str(via_cfg.get("lenovo_python") or cfg.get("lenovo_python") or "")
    if not all(Path(value).is_absolute() or PureWindowsPath(value).is_absolute() for value in (checkout, py_exe)):
        raise TLanError(
            "relay_config_missing",
            "The relay requires absolute Lenovo interpreter and checkout paths",
            exit_code=EXIT_INVALID,
        )
    # The signed working directory is the relay's Lenovo checkout.
    argv: list[str] = [py_exe, "-X", "utf8", "scripts/t_lan/host_local.py", action, "--target", cfg["target"]]

    if cfg.get("lenovo_targets_config"):
        argv.extend(["--config", str(cfg["lenovo_targets_config"])])
    else:
        wcfg = cfg.get("lenovo_worker_config") or cfg.get("worker_config")
        if wcfg:
            argv.extend(["--worker-config", str(wcfg)])
        q_remote = cfg.get("lenovo_queue_dir") or cfg.get("queue_dir")
        if q_remote:
            argv.extend(["--queue", str(q_remote)])
        k_remote = cfg.get("lenovo_key_file") or (None if cfg.get("lenovo_worker_config") else cfg.get("key_file"))
        if k_remote:
            argv.extend(["--key-file", str(k_remote), "--key-format", str(cfg.get("lenovo_key_format") or cfg["key_format"])])
        ws_remote = cfg.get("lenovo_worker_state_dir") or cfg.get("worker_state_dir")
        if ws_remote:
            argv.extend(["--worker-state-dir", str(ws_remote)])
        if action == "worker-start" and isinstance(cfg.get("host_launcher"), dict):
            hl = cfg["host_launcher"]
            if hl.get("mode"):
                argv.extend(["--launcher-mode", str(hl["mode"])])
            if hl.get("task_name"):
                argv.extend(["--task-name", str(hl["task_name"])])
            if hl.get("trigger_dir"):
                argv.extend(["--trigger-dir", str(hl["trigger_dir"])])

    if extra:
        argv.extend(extra)
    return argv


def _extract_relay_json(via_cfg: dict[str, Any], relay_receipt: dict[str, Any]) -> dict[str, Any]:
    job_id = validate_job_id(str(relay_receipt.get("job_id") or ""))
    payload = bridge_wait.peek_result(str(via_cfg["queue_dir"]), load_target_key(via_cfg), job_id)
    if payload is None or payload.get("output_truncated"):
        raise TLanError("relay_protocol_error", "Signed relay result missing or truncated", exit_code=EXIT_REFUSED)
    raw_stdout = str(payload.get("stdout") or "")
    lines = [ln.strip() for ln in raw_stdout.splitlines() if ln.strip()]
    for line in reversed(lines):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise TLanError(
        "relay_protocol_error",
        f"Secondary relay returned non-JSON host_local output (via_job_id={relay_receipt.get('job_id')})",
        exit_code=EXIT_INVALID,
        details={"via_job_id": relay_receipt.get("job_id"), "stdout_preview": raw_stdout[:300]},
    )


def _run_relay(
    *,
    action: str,
    cfg: dict[str, Any],
    via_cfg: dict[str, Any],
    via_store: StateStore,
    relay_op_id: str,
    extra_argv: list[str] | None = None,
    plan: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_via_pair(cfg, via_cfg)
    argv = _build_host_local_argv(cfg, via_cfg, action, extra_argv)
    timeout_s = min(60, int(via_cfg["job_timeout"]))
    relay_receipt, _ = run_short_job(
        cfg=via_cfg,
        store=via_store,
        params={"argv_json": json.dumps(argv), "dialect": "powershell", "timeout": timeout_s},
        op_id=relay_op_id,
        plan=plan,
        command_label=f"relay-{action}",
    )
    if plan:
        return relay_receipt, relay_receipt
    inner = _extract_relay_json(via_cfg, relay_receipt)
    expected_command = {"diagnose": "host-diagnose", "recover": "recover", "worker-start": "worker-start"}[action]
    if inner.get("target") != cfg["target"] or inner.get("command") != expected_command:
        raise TLanError("relay_protocol_error", "Host-local response target or action mismatch", exit_code=EXIT_INVALID)
    return inner, relay_receipt


def relay_diagnose(
    *,
    cfg: dict[str, Any],
    via_cfg: dict[str, Any],
    via_store: StateStore,
    op_id: str | None = None,
    state_dir_override: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Combine Dell queue readback with Lenovo-local host diagnostics relayed via healthy secondary."""
    target = cfg["target"]
    via_name = via_cfg["target"]
    dell_rep = diagnose_one_target(cfg, state_dir_override=state_dir_override)
    relay_op = _derive_relay_op_id(op_id, "diagnose", target)
    inner, relay_receipt = _run_relay(
        action="diagnose",
        cfg=cfg,
        via_cfg=via_cfg,
        via_store=via_store,
        relay_op_id=relay_op,
    )
    host_rep = inner.get("report") if isinstance(inner.get("report"), dict) else {}
    if not inner.get("ok") and inner.get("error"):
        err = inner["error"]
        raise TLanError(
            str(err.get("code") or "relay_diagnose_failed"),
            str(err.get("message") or "Host-local diagnose refused"),
            exit_code=int(inner.get("exit_code") or EXIT_INVALID),
            hint=err.get("hint"),
            next_actions=inner.get("next_actions"),
            details={"via_target": via_name, "via_job_id": relay_receipt.get("job_id"), **dict(err.get("details") or {})},
        )
    merged = {
        **dell_rep,
        "retained_claims": host_rep.get("retained_claims", dell_rep["retained_claims"]),
        "worker_state": host_rep.get("worker_state", dell_rep["worker_state"]),
        "health": host_rep.get("health", dell_rep["health"]),
        "pid_observable_locally": False,
        "pid_observed_on_host": cfg["execution_host"],
        "relayed": True,
        "via_target": via_name,
        "via_job_id": relay_receipt.get("job_id"),
    }
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": merged["health"] == "ready",
            "exit_code": EXIT_OK,
            "command": "diagnose",
            "target": target,
            "relayed": True,
            "via_target": via_name,
            "via_job_id": relay_receipt.get("job_id"),
            "isolation_verified": True,
            "isolation_conflicts": [],
            "healthy_targets": [target] if merged["health"] == "ready" else [],
            "degraded_targets": [target] if merged["health"] != "ready" else [],
            "targets": [merged],
            "next_actions": build_next_actions(
                [
                    {
                        "kind": f"recover_{target}",
                        "command": f"t-lan recover --target {target} --job-id {merged['retained_claims'][0]['job_id']} --via {via_name} --plan",
                        "reason": f"Plan host-bound recovery on {target!r} via {via_name!r}",
                        "args": {"target": target, "via": via_name, "job_id": merged["retained_claims"][0]["job_id"]},
                    }
                ]
                if merged.get("retained_claims")
                else []
            ),
        },
        EXIT_OK,
    )


def relay_recover(
    *,
    cfg: dict[str, Any],
    store: StateStore,
    via_cfg: dict[str, Any],
    via_store: StateStore,
    op_id: str | None = None,
    job_id: str | None = None,
    plan: bool = False,
    settle_crash: bool = False,
) -> tuple[dict[str, Any], int]:
    """Relay host-bound crash inspection/settlement through healthy secondary and verify on Dell."""
    validate_via_pair(cfg, via_cfg)
    target = cfg["target"]
    via_name = via_cfg["target"]
    if not op_id and not job_id:
        raise TLanError("recovery_id_required", "Provide --op-id and/or --job-id to recover", exit_code=EXIT_INVALID)

    if op_id:
        _check_cross_target_op(store, op_id)
        rec = store.get_operation(op_id)
        if rec is None:
            raise TLanError("op_not_found", f"No operation {op_id!r} in target {target!r}", exit_code=EXIT_INVALID)
        if job_id and not rec.get("job_id"):
            raise TLanError("job_op_mismatch", f"--op-id {op_id} has no bound job", exit_code=EXIT_INVALID)
        if rec and rec.get("job_id"):
            bound_jid = str(rec["job_id"])
            if job_id and validate_job_id(job_id) != bound_jid:
                raise TLanError("target_or_id_mismatch", f"--job-id {job_id} mismatches --op-id {op_id} bound job {bound_jid}", exit_code=EXIT_INVALID)
            job_id = bound_jid

    clean_jid = validate_job_id(job_id or "")
    key = load_target_key(cfg)
    queue_dir = Path(cfg["queue_dir"])
    if not queue_dir.is_dir() or not (queue_dir / "jobs").is_dir() or not (queue_dir / "results").is_dir():
        raise TLanError("queue_missing", f"Queue unavailable for target {target!r} at {queue_dir}", exit_code=EXIT_INVALID)

    # Queue-only readback on Dell first: adopt finished result or refuse tamper without needing relay.
    status_obj = bridge_wait.job_status(str(queue_dir), key, clean_jid)
    outcome = status_obj.get("outcome")
    if outcome == bridge_wait.FINISHED:
        payload = bridge_wait.peek_result(str(queue_dir), key, clean_jid)
        if payload is not None:
            receipt, rc = _build_receipt_from_payload(
                command="recover", target=target, op_id=op_id or clean_jid, job_id=clean_jid, payload=payload, resumed=True
            )
            receipt.update({"original_checked_first": True, "recovery_action": "adopted_verified_result", "resubmit_performed": False})
            if op_id:
                store.upsert_operation(op_id, {"status": "completed" if rc == EXIT_OK else "failed", "exit_code": rc, "job_id": clean_jid, "lan_job_status": status_obj, "raw_result": payload})
            return receipt, rc
    if outcome == bridge_wait.REFUSED:
        return (
            {"schema": SCHEMA_VERSION, "ok": False, "exit_code": EXIT_REFUSED, "command": "recover", "target": target, "op_id": op_id, "job_id": clean_jid, "original_checked_first": True, "recovery_action": "refused_unverifiable", "resubmit_performed": False, "lan_job_status": status_obj, "next_actions": []},
            EXIT_REFUSED,
        )

    extra = ["--job-id", clean_jid]
    if plan:
        extra.append("--plan")
    if settle_crash:
        extra.append("--settle-crash")
    mode_tag = "plan" if plan else ("settle" if settle_crash else "inspect")
    relay_base = _derive_relay_op_id(op_id or clean_jid, f"rec-{mode_tag}", target)
    pointer = _derive_relay_op_id(clean_jid, f"pointer-{mode_tag}", target)
    with via_store.operation_lock(pointer):
        previous = via_store.get_operation(pointer)
        relay_op = str(previous["relay_op"]) if previous else relay_base
        if previous:
            record = via_store.get_operation(relay_op)
            if record and record.get("job_id"):
                jid = validate_job_id(str(record["job_id"]))
                secondary_key = load_target_key(via_cfg)
                status = bridge_wait.job_status(str(via_cfg["queue_dir"]), secondary_key, jid)
                if status.get("outcome") == bridge_wait.REFUSED:
                    raise TLanError("bridge_result_unverifiable", "Previous relay envelope failed verification", exit_code=EXIT_REFUSED)
                if status.get("outcome") == bridge_wait.FINISHED:
                    payload = bridge_wait.peek_result(str(via_cfg["queue_dir"]), secondary_key, jid)
                    if (payload and payload.get("status") == "error" and payload.get("exit_code") == EXIT_UNKNOWN
                            and payload.get("termination") == "exit" and not payload.get("output_truncated")):
                        prior = _extract_relay_json(via_cfg, {"job_id": jid})
                        if (prior.get("command") == "recover" and prior.get("target") == target
                                and prior.get("job_id") == clean_jid and prior.get("exit_code") == EXIT_UNKNOWN
                                and prior.get("ok") is False and prior.get("lock_preserved") is True
                                and prior.get("resubmit_performed") is False
                                and prior.get("recovery_action") in ("refused_owner_active", "refused_child_tree_active")):
                            original = bridge_wait.job_status(str(queue_dir), key, clean_jid)
                            if original.get("outcome") in (bridge_wait.FINISHED, bridge_wait.REFUSED):
                                raise TLanError("recovery_recheck_required", "Original job changed; repeat recovery to read it back", exit_code=EXIT_UNKNOWN)
                            relay_op = generate_op_id("via")
        via_store.upsert_operation(pointer, {"relay_op": relay_op})
        inner, relay_receipt = _run_relay(
            action="recover", cfg=cfg, via_cfg=via_cfg, via_store=via_store,
            relay_op_id=relay_op, extra_argv=extra, plan=False,
        )
    if inner.get("error"):
        err = inner["error"]
        raise TLanError(
            str(err.get("code") or "relay_recover_failed"),
            str(err.get("message") or "Host-local recover failed"),
            exit_code=int(inner.get("exit_code") or EXIT_INVALID),
            hint=err.get("hint"),
            details={"target": target, "via_target": via_name, "via_job_id": relay_receipt.get("job_id"), **dict(err.get("details") or {})},
            next_actions=list(inner.get("next_actions") or []),
        )

    inner.update(
        {
            "target": target,
            "op_id": op_id,
            "relayed": True,
            "via_target": via_name,
            "via_job_id": relay_receipt.get("job_id"),
            "observed_on_host": cfg["execution_host"],
        }
    )

    if inner.get("recovery_settled"):
        # Dell independently MAC-verifies primary's sealed result and release.
        settled_result = bridge_wait.peek_result(str(queue_dir), key, clean_jid)
        release_path = queue_dir / "releases" / f"{clean_jid}.json"
        if settled_result is None or not release_path.is_file():
            raise TLanError("recovery_unverified", f"Primary result/release missing or unverifiable on Dell after relay settlement of {clean_jid}", exit_code=EXIT_REFUSED)
        try:
            bridge.open_envelope(release_path.read_bytes(), key, "release", clean_jid)
        except (bridge.BridgeError, bridge.ProtocolError, OSError) as exc:
            raise TLanError("recovery_unverified", f"Primary release MAC verification failed for {clean_jid}: {exc}", exit_code=EXIT_REFUSED) from exc
        inner["dell_verified_settlement"] = True
        inner["release_published"] = True
        inner["next_actions"] = build_next_actions(
            [
                {"kind": "worker-start", "command": f"t-lan worker-start --target {target} --via {via_name}", "reason": "Start target worker via out-of-job-object host launcher", "args": {"target": target, "via": via_name}},
                {"kind": "canary", "command": f"t-lan canary --target {target}", "reason": "Verify primary queue executes signed canary job", "args": {"target": target}},
            ]
        )
        if op_id:
            store.upsert_operation(
                op_id,
                {"status": "failed", "terminal_outcome": settled_result.get("termination") or "unknown", "reconciled": True, "exit_code": EXIT_UNKNOWN, "job_id": clean_jid, "raw_result": settled_result},
            )
    elif inner.get("recovery_action") in ("planned_crash_settlement", "ready_to_settle_crash"):
        inner["next_actions"] = build_next_actions(
            [{"kind": "recover", "command": f"t-lan recover --target {target} --job-id {clean_jid} --via {via_name} --settle-crash", "reason": "Settle crash-abandoned job on Lenovo via secondary relay", "args": {"target": target, "job_id": clean_jid, "via": via_name, "settle_crash": True}}]
        )

    rc = int(inner.get("exit_code") if inner.get("exit_code") is not None else (EXIT_OK if inner.get("ok") else EXIT_UNKNOWN))
    return inner, rc


def relay_worker_start(
    *,
    cfg: dict[str, Any],
    via_cfg: dict[str, Any],
    via_store: StateStore,
    op_id: str | None = None,
    plan: bool = False,
) -> tuple[dict[str, Any], int]:
    """Start target worker on Lenovo via --via secondary + preconfigured out-of-Job-Object host_launcher."""
    validate_via_pair(cfg, via_cfg)
    target = cfg["target"]
    via_name = via_cfg["target"]
    if plan:
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "planned": True,
                "command": "worker-start",
                "target": target,
                "relayed": True,
                "via_target": via_name,
                "execution_host": cfg["execution_host"],
                "scope": "worker-launch",
                "process_started": False,
                "job_outcome": "not-evaluated",
                "queue_verified": False,
                "launcher_outside_job_object": True,
                "next_actions": [],
            },
            EXIT_OK,
        )

    relay_op = _derive_relay_op_id(op_id, "worker-start", target)
    inner, relay_receipt = _run_relay(
        action="worker-start",
        cfg=cfg,
        via_cfg=via_cfg,
        via_store=via_store,
        relay_op_id=relay_op,
    )
    if inner.get("error"):
        err = inner["error"]
        raise TLanError(
            str(err.get("code") or "host_launch_failed"),
            str(err.get("message") or f"Host-local worker start failed on {target!r}"),
            exit_code=int(inner.get("exit_code") or EXIT_INVALID),
            hint=err.get("hint"),
            next_actions=inner.get("next_actions"),
            details={**dict(err.get("details") or {}), "target": target, "via_target": via_name, "via_job_id": relay_receipt.get("job_id"), "process_started": False, "queue_verified": False},
        )
    started = bool(inner.get("process_started"))
    rc = EXIT_OK if started else int(inner.get("exit_code") or EXIT_INVALID)
    return (
        {
            "schema": SCHEMA_VERSION,
            "ok": started,
            "exit_code": rc,
            "command": "worker-start",
            "target": target,
            "relayed": True,
            "via_target": via_name,
            "via_job_id": relay_receipt.get("job_id"),
            "launcher_host": cfg["execution_host"],
            "launcher_mode": inner.get("launcher_mode"),
            "launcher_outside_job_object": bool(inner.get("launcher_outside_job_object", True)),
            "scope": "worker-launch",
            "process_started": started,
            "job_outcome": "not-evaluated",
            "queue_verified": False,
            "roles": inner.get("roles", []),
            "launch_receipt": inner.get("launch_receipt") or {},
            "next_actions": build_next_actions(
                [{"kind": "canary", "command": f"t-lan canary --target {target}", "reason": "Prove primary queue executes signed canary after out-of-job-object launch", "args": {"target": target}}]
                if started
                else []
            ),
        },
        rc,
    )



from .relay_verify import relay_worker_verify  # noqa: E402
