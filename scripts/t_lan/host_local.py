"""Tightly scoped Lenovo-host-local execution entrypoints invoked only via signed relay or local service."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import uuid
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _SCRIPTS_DIR = str(Path(__file__).resolve().parents[1])
    if _SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, _SCRIPTS_DIR)
    __package__ = "t_lan"

from t_lan import SCHEMA_VERSION  # noqa: E402
from t_lan._foundation import worker_launch, worker_reasons  # noqa: E402
from t_lan.config import has_local_pid_authority, resolve_target_config  # noqa: E402
from t_lan.diagnostics import diagnose_one_target  # noqa: E402
from t_lan.models import (  # noqa: E402
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    TLanError,
    validate_job_id,
    validate_target_name,
)
from t_lan.recovery import recover_target_operation  # noqa: E402
from t_lan.state import StateStore  # noqa: E402
from t_lan.worker_ops import _load_and_verify_worker_cfg  # noqa: E402
from t_lan.host_launcher_service import _serve_launcher  # noqa: E402

LAUNCH_TRIGGER_SCHEMA = "t-lan/launch-trigger/1"
_TASK_NAME_RE = re.compile(r"^[A-Za-z0-9._\\-]{1,128}$")


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _resolve_host_cfg(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if getattr(args, "queue", None):
        overrides["queue"] = args.queue
    if getattr(args, "key_file", None):
        overrides["key_file"] = args.key_file
    if getattr(args, "key_format", None):
        overrides["key_format"] = args.key_format
    if getattr(args, "worker_config", None):
        overrides["worker_config"] = args.worker_config
    if getattr(args, "state_dir", None):
        overrides["state_dir"] = args.state_dir
    if getattr(args, "wait", None) is not None:
        overrides["wait"] = args.wait
    if getattr(args, "poll", None) is not None:
        overrides["poll"] = args.poll

    # Hydrate any omitted Lenovo-local queue/key fields from worker_config on Lenovo.
    wcfg_path = getattr(args, "worker_config", None)
    if wcfg_path:
        wp = Path(str(wcfg_path))
        if wp.is_file():
            try:
                wraw = json.loads(wp.read_text(encoding="utf-8-sig"))
                if isinstance(wraw, dict):
                    if wraw.get("queueDir") and not overrides.get("queue"):
                        overrides["queue"] = str(wraw["queueDir"])
                    if wraw.get("keyFile") and not overrides.get("key_file"):
                        overrides["key_file"] = str(wraw["keyFile"])
                    if wraw.get("keyFormat") and not overrides.get("key_format"):
                        overrides["key_format"] = str(wraw["keyFormat"])
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass

    cfg = resolve_target_config(
        config_path=getattr(args, "config", None),
        target=args.target,
        overrides=overrides,
    )
    if getattr(args, "worker_state_dir", None):
        cfg["worker_state_dir"] = str(args.worker_state_dir)
    if getattr(args, "launcher_mode", None) or getattr(args, "task_name", None) or getattr(args, "trigger_dir", None):
        hl = dict(cfg.get("host_launcher") or {})
        if getattr(args, "launcher_mode", None):
            hl["mode"] = str(args.launcher_mode)
        if getattr(args, "task_name", None):
            hl["task_name"] = str(args.task_name)
        if getattr(args, "trigger_dir", None):
            hl["trigger_dir"] = str(args.trigger_dir)
        cfg["host_launcher"] = hl

    if not has_local_pid_authority(cfg):
        raise TLanError(
            "host_authority_refused",
            f"host_local for {cfg['target']!r} refused: caller_host={cfg['caller_host']!r} does not match execution_host={cfg['execution_host']!r}",
            exit_code=EXIT_INVALID,
            details={
                "target": cfg["target"],
                "caller_host": cfg["caller_host"],
                "execution_host": cfg["execution_host"],
                "caller_pid_authority": cfg["caller_pid_authority"],
                "pid_authority": cfg["pid_authority"],
            },
        )
    return cfg


def _verify_task_action(exe: str, task: str, cfg: dict[str, Any], wpath: Path | None, wcfg: dict[str, Any]) -> None:
    try:
        python = str(cfg.get("lenovo_python") or wcfg.get("python") or "")
        if not python or not Path(python).is_absolute() or wpath is None or not wpath.is_absolute():
            raise ValueError("absolute Python and worker config required")
        result = subprocess.run([exe, "/Query", "/TN", task, "/XML"], capture_output=True, text=True, check=False, timeout=20)
        if result.returncode:
            raise ValueError("task query failed")
        root = ET.fromstring(result.stdout)
        actions = root.findall("{*}Actions")
        if len(actions) != 1 or len(actions[0]) != 1 or actions[0][0].tag.split("}")[-1] != "Exec":
            raise ValueError("expected exactly one Exec action")
        action = actions[0][0]
        fields = {child.tag.split("}")[-1]: (child.text or "").strip() for child in action}
        if len(fields) != len(action) or set(fields) - {"Command", "Arguments", "WorkingDirectory"}:
            raise ValueError("ambiguous action")
        args = [arg.strip('"') for arg in shlex.split(fields.get("Arguments", ""), posix=False)]
        expected = [str(Path(worker_launch.__file__).resolve()), "--config", str(wpath)]
        norm = lambda value: os.path.normcase(os.path.normpath(value))
        if norm(fields.get("Command", "")) != norm(python) or len(args) != 3 or norm(args[0]) != norm(expected[0]) or args[1] != expected[1] or norm(args[2]) != norm(expected[2]):
            raise ValueError("task action does not bind expected launcher and config")
        cwd = fields.get("WorkingDirectory")
        if cwd and (not Path(cwd).is_absolute() or norm(cwd) != norm(str(Path(worker_launch.__file__).resolve().parents[2]))):
            raise ValueError("unexpected task working directory")
    except (OSError, subprocess.SubprocessError, ET.ParseError, ValueError) as exc:
        raise TLanError("host_launcher_refused", f"Scheduled task action unverifiable: {exc}", exit_code=EXIT_INVALID) from exc


def _bound_role(state_dir: Path, role: str, config: dict[str, Any]) -> dict[str, Any]:
    try:
        queue = worker_launch._abs(str(config["queueDir"]), "queueDir")
        shared = worker_launch._abs(str(config["sharedDir"]), "sharedDir")
        key = worker_launch._abs(str(config["keyFile"]), "keyFile")
        trash = worker_launch._abs(str(config["trashDir"]), "trashDir")
        worker_dir = Path(str(config.get("workerDir") or str(worker_launch.HERE)))
        python = str(config.get("python") or worker_launch.proc.python_executable())
        cwd = str(config.get("workerCwd") or "")
        if role == "worker":
            command = config.get("workerCommand") or [python, str(worker_dir / "worker.py"), "--queue", str(queue), "--key-file", str(key), "--key-format", str(config.get("keyFormat", "raw")), "--shared", str(shared), "--poll", str(config.get("workerPoll", 5))]
            marker = str(config.get("workerMarker") or (worker_dir / "worker.py").name)
            binding = {"queue": str(queue), "key_file": str(key), "cwd": cwd}
        else:
            command = config.get("cleanerCommand") or [python, str(worker_launch._default_cleaner(worker_dir)), "--shared", str(shared), "--queue-dir", str(queue), "--trash-dir", str(trash), "--interval", str(config.get("cleanerInterval", 300))]
            marker = str(config.get("cleanerMarker") or "cleaner.py")
            binding = {"shared": str(shared), "trash_dir": str(trash), "cwd": cwd}
        state, pid = worker_launch._inspect_role(state_dir, role, [str(p) for p in command], marker, binding)
        return {"alive": state == "running", "pid": pid}
    except (KeyError, ValueError, worker_reasons.Refusal) as exc:
        raise TLanError("worker_identity_refused", f"Cannot verify {role} identity: {exc}", exit_code=EXIT_INVALID) from exc


def _poll_worker_alive(state_dir: Path, timeout_s: float, wcfg: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.5, timeout_s)
    last_w = _bound_role(state_dir, "worker", wcfg)
    last_c = _bound_role(state_dir, "cleaner", wcfg)
    while time.monotonic() < deadline:
        last_w = _bound_role(state_dir, "worker", wcfg)
        last_c = _bound_role(state_dir, "cleaner", wcfg)
        if last_w.get("alive") and last_c.get("alive"):
            break
        time.sleep(0.1)
    return {"state_dir": str(state_dir), "worker": last_w, "cleaner": last_c}


def _trigger_out_of_job_launch(cfg: dict[str, Any], *, plan: bool = False) -> tuple[dict[str, Any], int]:
    target = cfg["target"]
    launcher = cfg.get("host_launcher")
    if not isinstance(launcher, dict) or not launcher.get("mode"):
        raise TLanError(
            "host_launcher_not_configured",
            f"Target {target!r} has no preconfigured out-of-Job-Object host_launcher; refusing launch inside relay Job Object",
            exit_code=EXIT_INVALID,
            hint="Configure preprovisioned host_launcher (mode='scheduled_task' or mode='local_service') on Lenovo target config",
            details={"target": target, "process_started": False, "queue_verified": False},
        )

    mode = str(launcher["mode"])
    if mode not in ("scheduled_task", "local_service"):
        raise TLanError(
            "host_launcher_invalid",
            f"Unsupported host_launcher mode {mode!r} for target {target!r}",
            exit_code=EXIT_INVALID,
        )

    # Validate target-bound worker_config locally on Lenovo if present.
    wcfg_info: dict[str, Any] = {}
    if cfg.get("worker_config"):
        wpath, wcfg_info = _load_and_verify_worker_cfg(cfg)
    else:
        wpath = None

    if not all(wcfg_info.get(field) for field in ("queueDir", "keyFile", "sharedDir", "trashDir", "stateDir")):
        raise TLanError("worker_config_invalid", "Worker config lacks required target bindings", exit_code=EXIT_INVALID)
    state_dir_raw = cfg.get("worker_state_dir") or wcfg_info.get("stateDir")
    if not state_dir_raw:
        raise TLanError("worker_config_invalid", f"Target {target!r} requires worker_state_dir/stateDir on Lenovo", exit_code=EXIT_INVALID)
    state_dir = Path(str(state_dir_raw))
    if not wpath or not wcfg_info.get("stateDir") or os.path.normcase(os.path.abspath(str(state_dir))) != os.path.normcase(os.path.abspath(str(wcfg_info["stateDir"]))):
        raise TLanError("target_mismatch", "Worker state directory does not match worker config", exit_code=EXIT_INVALID)

    if mode == "scheduled_task":
        task_name = str(launcher.get("task_name") or "").strip()
        if not task_name or not _TASK_NAME_RE.fullmatch(task_name):
            raise TLanError("host_launcher_invalid", f"Invalid scheduled task name for {target!r}", exit_code=EXIT_INVALID)
        allowlisted = launcher.get("allowlisted_tasks")
        if isinstance(allowlisted, list) and task_name not in allowlisted:
            raise TLanError("host_launcher_refused", f"Task {task_name!r} is not in allowlisted_tasks", exit_code=EXIT_INVALID)
        if plan:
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
                    "launcher_mode": "scheduled_task",
                    "launcher_task": task_name,
                    "launcher_outside_job_object": True,
                    "worker_config": str(wpath) if wpath else None,
                },
                EXIT_OK,
            )
        schtasks_exe = str(launcher.get("schtasks_exe") or "schtasks.exe")
        _verify_task_action(schtasks_exe, task_name, cfg, wpath, wcfg_info)
        proc = subprocess.run([schtasks_exe, "/Run", "/TN", task_name], capture_output=True, text=True, check=False, timeout=20)
        if proc.returncode != 0:
            raise TLanError(
                "host_launch_failed",
                f"Preprovisioned scheduled task {task_name!r} failed to run (exit={proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                exit_code=EXIT_INVALID,
                details={"target": target, "launcher_mode": "scheduled_task", "task_name": task_name, "process_started": False},
            )
        ws = _poll_worker_alive(state_dir, min(12.0, float(cfg.get("wait", 12.0))), wcfg_info)
        started = bool(ws["worker"].get("alive") and ws["cleaner"].get("alive"))
        return (
            {
                "schema": SCHEMA_VERSION,
                "ok": started,
                "exit_code": EXIT_OK if started else EXIT_UNKNOWN,
                "command": "worker-start",
                "target": target,
                "scope": "worker-launch",
                "process_started": started,
                "job_outcome": "not-evaluated",
                "queue_verified": False,
                "launcher_mode": "scheduled_task",
                "launcher_task": task_name,
                "launcher_outside_job_object": True,
                "worker_state": ws,
                "roles": [
                    {"role": "worker", "state": "running" if ws["worker"].get("alive") else "not-observed", "pid": ws["worker"].get("pid")},
                    {"role": "cleaner", "state": "running" if ws["cleaner"].get("alive") else "not-observed", "pid": ws["cleaner"].get("pid")},
                ],
            },
            EXIT_OK if started else EXIT_UNKNOWN,
        )

    # mode == "local_service" (preprovisioned host trigger daemon outside relay Job Object)
    trigger_raw = launcher.get("trigger_dir")
    if not trigger_raw:
        raise TLanError("host_launcher_invalid", "local_service launcher requires trigger_dir", exit_code=EXIT_INVALID)
    trigger_dir = Path(str(trigger_raw))
    if not trigger_dir.is_absolute() or not trigger_dir.is_dir():
        raise TLanError("host_launcher_unavailable", f"Preprovisioned trigger_dir not found: {trigger_dir}", exit_code=EXIT_INVALID)

    if plan:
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
                "launcher_mode": "local_service",
                "launcher_outside_job_object": True,
                "worker_config": str(wpath) if wpath else None,
            },
            EXIT_OK,
        )

    req_id = uuid.uuid4().hex[:16]
    trig_tmp = trigger_dir / f".{req_id}.trigger.tmp"
    trig_path = trigger_dir / f"{req_id}.trigger.json"
    done_path = trigger_dir / f"{req_id}.done.json"
    trig_tmp.write_text(json.dumps({"schema": LAUNCH_TRIGGER_SCHEMA, "target": target, "request_id": req_id}), encoding="utf-8")
    os.replace(trig_tmp, trig_path)

    deadline = time.monotonic() + min(15.0, float(cfg.get("wait", 15.0)))
    done_data: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if done_path.is_file():
            try:
                done_data = json.loads(done_path.read_text(encoding="utf-8"))
                break
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.05)

    if done_data is None:
        raise TLanError(
            "host_launcher_timeout",
            f"Preprovisioned out-of-job-object host launcher did not respond for target {target!r}",
            exit_code=EXIT_UNKNOWN,
            details={"target": target, "request_id": req_id, "process_started": False},
        )
    with contextlib.suppress(OSError):
        done_path.unlink()

    if not isinstance(done_data, dict) or done_data.get("target") != target or done_data.get("request_id") != req_id:
        raise TLanError("host_launcher_invalid", "Local service receipt target or request mismatch", exit_code=EXIT_INVALID)
    launch_receipt = done_data.get("launch_receipt") if isinstance(done_data.get("launch_receipt"), dict) else {}
    started = bool(done_data.get("ok") and launch_receipt.get("outcome") == "ready")
    ws = _poll_worker_alive(state_dir, 2.0, wcfg_info) if started else {"state_dir": str(state_dir), "worker": {}, "cleaner": {}}
    started = started and bool(ws["worker"].get("alive") and ws["cleaner"].get("alive"))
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
            "launcher_mode": "local_service",
            "launcher_outside_job_object": True,
            "roles": launch_receipt.get("roles", []),
            "launch_receipt": launch_receipt,
            "worker_state": ws,
        },
        exit_code,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="t_lan.host_local")
    sub = parser.add_subparsers(dest="action", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--target", required=True)
        p.add_argument("--config")
        p.add_argument("--queue")
        p.add_argument("--key-file")
        p.add_argument("--key-format")
        p.add_argument("--worker-config")
        p.add_argument("--worker-state-dir")
        p.add_argument("--state-dir")
        p.add_argument("--wait", type=float)
        p.add_argument("--poll", type=float)

    p_diag = sub.add_parser("diagnose")
    add_common(p_diag)

    p_rec = sub.add_parser("recover")
    add_common(p_rec)
    p_rec.add_argument("--job-id", required=True)
    p_rec.add_argument("--op-id")
    p_rec.add_argument("--plan", action="store_true")
    p_rec.add_argument("--settle-crash", action="store_true")

    p_ws = sub.add_parser("worker-start")
    add_common(p_ws)
    p_ws.add_argument("--plan", action="store_true")
    p_ws.add_argument("--launcher-mode")
    p_ws.add_argument("--task-name")
    p_ws.add_argument("--trigger-dir")

    p_srv = sub.add_parser("serve-launcher")
    p_srv.add_argument("--trigger-dir", required=True)
    p_srv.add_argument("--allowlist-file", required=True)
    p_srv.add_argument("--poll", type=float, default=0.05)
    p_srv.add_argument("--max-requests", type=int, default=0)
    p_srv.add_argument("--stop-file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.action == "serve-launcher":
        return _serve_launcher(args)

    try:
        cfg = _resolve_host_cfg(args)
        if args.action == "diagnose":
            rep = diagnose_one_target(cfg, state_dir_override=args.state_dir)
            payload = {"schema": SCHEMA_VERSION, "ok": True, "exit_code": EXIT_OK, "command": "host-diagnose", "target": cfg["target"], "report": rep}
            print(_dump_json(payload))
            return EXIT_OK
        if args.action == "recover":
            store = StateStore(args.state_dir or cfg.get("state_dir"), target=cfg["target"])
            payload, rc = recover_target_operation(
                cfg=cfg,
                store=store,
                op_id=args.op_id,
                job_id=validate_job_id(args.job_id),
                plan=bool(args.plan),
                settle_crash=bool(args.settle_crash),
            )
            print(_dump_json(payload))
            return rc
        if args.action == "worker-start":
            payload, rc = _trigger_out_of_job_launch(cfg, plan=bool(args.plan))
            print(_dump_json(payload))
            return rc
    except TLanError as exc:
        print(_dump_json({"schema": SCHEMA_VERSION, "command": {"diagnose": "host-diagnose", "recover": "recover", "worker-start": "worker-start"}[args.action], "target": args.target, **exc.to_dict()}))
        return exc.exit_code
    return EXIT_INVALID


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
