"""Unified CLI dispatcher for t-lan derived directly from spec.py."""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .bridge_ops import inspect_status, run_short_job, wait_existing_job
from .config import list_targets_config, resolve_target_config
from .diagnostics import diagnose_targets
from .evals import run_evals
from .logging_jsonl import default_log_path, log_event, redact_cli_argv
from .models import EXIT_INVALID, EXIT_OK, TLanError, validate_op_id
from .pipeline import run_pipeline
from .recovery import recover_target_operation
from .relay import relay_diagnose, relay_recover, relay_worker_start, relay_worker_verify
from .spec import COMMAND_SPECS, COMMON_OPTIONS, get_command_spec, render_human_help, render_json_help
from .state import StateStore, generate_op_id
from .validate import _read_command_text, validate_command_offline
from .worker_ops import run_canary, start_target_worker, verify_worker_and_queue
from .workflows import render_workflows


def _dump_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _add_spec_options(parser: argparse.ArgumentParser, opt_list: list[dict[str, Any]], seen: set[str]) -> None:
    for opt in opt_list:
        name = str(opt["name"])
        if name in seen:
            continue
        seen.add(name)
        otype = opt.get("type", "string")
        kwargs: dict[str, Any] = {}
        if otype == "boolean":
            kwargs["action"] = "store_true"
        elif otype == "string_list":
            kwargs["action"] = "append"
            kwargs["default"] = None
        elif otype == "integer":
            kwargs["type"] = int
        elif otype == "float":
            kwargs["type"] = float
        else:
            if opt.get("choices"):
                kwargs["choices"] = tuple(opt["choices"])
            if "default" in opt:
                kwargs["default"] = opt["default"]
        parser.add_argument(name, **kwargs)


class _CliParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(EXIT_INVALID)


def _build_parser(command: str | None = None, target_command: str | None = None) -> argparse.ArgumentParser:
    parser = _CliParser(prog="t-lan", add_help=False, allow_abbrev=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--json", action="store_true")

    seen: set[str] = {"-h", "--help", "--json", "--dry-run", "--plan"}
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")

    _add_spec_options(parser, COMMON_OPTIONS, seen)
    if command is None:
        for cmd_spec in COMMAND_SPECS:
            _add_spec_options(parser, cmd_spec.get("options") or [], seen)
    else:
        cmd_spec = get_command_spec(command)
        if cmd_spec is not None:
            _add_spec_options(parser, cmd_spec.get("options") or [], seen)
            if command == "validate" and target_command:
                t_spec = get_command_spec(target_command)
                if t_spec is not None:
                    _add_spec_options(parser, t_spec.get("options") or [], seen)

    parser.add_argument("cli_command", nargs="?")
    return parser


def _cfg_overrides(args: argparse.Namespace) -> dict[str, Any]:
    keys = (
        "queue",
        "key_file",
        "key_format",
        "lenovo_python",
        "lenovo_checkout",
        "expected_cwd",
        "worker_config",
        "shared_dell_dir",
        "shared_lenovo_dir",
        "state_dir",
        "wait",
        "poll",
        "job_timeout",
        "max_output",
    )
    return {k: getattr(args, k, None) for k in keys}


def _bind_readback_options(payload: dict[str, Any], args: argparse.Namespace) -> None:
    """Make suggested readbacks use the same explicit queue and journal settings."""
    names = (
        "config", "queue", "key_file", "key_format", "lenovo_checkout", "expected_cwd",
        "shared_dell_dir", "shared_lenovo_dir", "state_dir", "log_file",
    )
    options = {name: getattr(args, name) for name in names if getattr(args, name, None) is not None}
    if not options:
        return
    for action in payload.get("next_actions", ()):
        if action["kind"] not in {"status", "wait"}:
            continue
        action["args"].update(options)
        for name, value in options.items():
            literal = str(value).replace("'", "''")
            flag = name.replace("_", "-")
            action["command"] += f" --{flag} '{literal}'"


def _emit_cli_parse_error(argv: list[str] | None, started: float, exit_val: int, message: str) -> int:
    op_id = generate_op_id("cli")
    log_parser = _CliParser(add_help=False, allow_abbrev=False)
    log_parser.add_argument("--log-file", nargs="?", action="append", default=[])
    parsed, _ = log_parser.parse_known_args(argv or [])
    log_path = next((p for p in reversed(parsed.log_file) if p is not None), None)
    cmd = next((tok for tok in (argv or []) if get_command_spec(tok)), "cli")
    log_event(
        op_id=op_id,
        command=cmd,
        target=None,
        status="error" if exit_val != 0 else "ok",
        exit_code=exit_val,
        duration_ms=int((time.monotonic() - started) * 1000),
        error_code="invalid_cli_args" if exit_val != 0 else None,
        error_reason=message if exit_val != 0 else None,
        args={"argv": redact_cli_argv(argv)},
        log_path=log_path,
    )
    print(
        _dump_json(
            {
                "schema": SCHEMA_VERSION,
                "ok": False,
                "exit_code": exit_val,
                "op_id": op_id,
                "error": {"code": "invalid_cli_args", "message": message},
            }
        )
    )
    return exit_val


def _handle_help(args: argparse.Namespace) -> int:
    """Render root/subcommand help strictly read-only with zero file, log, or queue writes."""
    cli_cmd = getattr(args, "cli_command", None)
    unknown_help = bool(cli_cmd and get_command_spec(cli_cmd) is None)
    exit_code = EXIT_INVALID if unknown_help else EXIT_OK
    path = str(default_log_path(args.log_file))
    if args.json:
        help_payload = render_json_help(cli_cmd)
        if not cli_cmd:
            help_payload["log_file"] = path
        print(_dump_json(help_payload))
    else:
        help_text = render_human_help(cli_cmd)
        if not cli_cmd:
            encoded_path = base64.b64encode(path.encode("utf-8")).decode("ascii")
            help_text += f"\n\nLocal call log: {path}\n" + (
                f"PowerShell: $log = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded_path}')); "
                "if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding utf8 -Tail 20 } else { 'No log yet' }"
            )
        print(help_text)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "routing":
        from routing_guard import main as routing_main

        return routing_main(argv[1:])
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
        return _emit_cli_parse_error(argv, started, EXIT_INVALID if code != 0 else EXIT_OK, "Invalid CLI arguments")

    if args.help or not args.cli_command:
        return _handle_help(args)

    command = str(args.cli_command)
    cmd_spec = get_command_spec(command)
    target_cmd = getattr(args, "target_command", None)
    if cmd_spec is not None and not (command == "validate" and get_command_spec(target_cmd or "") is None):
        strict_parser = _build_parser(command=command, target_command=target_cmd)
        try:
            args = strict_parser.parse_args(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
            return _emit_cli_parse_error(
                argv,
                started,
                EXIT_INVALID if code != 0 else EXIT_OK,
                f"Invalid or unsupported CLI options for command '{command}'",
            )

    try:
        op_id = validate_op_id(args.op_id) if args.op_id else None
    except TLanError as op_err:
        err_op = generate_op_id("cli")
        log_event(
            op_id=err_op,
            command=command,
            target=args.target,
            status="error",
            exit_code=op_err.exit_code,
            duration_ms=int((time.monotonic() - started) * 1000),
            error_code=op_err.code,
            error_reason=op_err.message,
            args={"argv": redact_cli_argv(argv), "op_id": args.op_id},
            log_path=args.log_file,
        )
        print(_dump_json({"schema": SCHEMA_VERSION, "op_id": err_op, "command": command, **op_err.to_dict()}))
        return op_err.exit_code

    result_payload: dict[str, Any] = {}
    exit_code = EXIT_OK
    error_code: str | None = None
    error_reason: str | None = None
    target_logged: str | None = args.target
    job_id_logged: str | None = getattr(args, "job_id", None)

    try:
        if cmd_spec is None:
            raise TLanError("unknown_command", f"Unknown command: {command}", exit_code=EXIT_INVALID)
        if args.plan and not cmd_spec.get("supports_plan"):
            raise TLanError(
                "plan_unsupported",
                f"--plan/--dry-run is not supported for command '{command}'",
                exit_code=EXIT_INVALID,
            )

        overrides = _cfg_overrides(args)
        if command == "workflows":
            result_payload = render_workflows()
        elif command == "validate":
            result_payload = validate_command_offline(args.target_command, args)
        elif command == "eval":
            result_payload, exit_code = run_evals(baseline_path=args.baseline, metrics_out=args.metrics_out)
        elif command == "targets":
            cfgs = list_targets_config(config_path=args.config, target=args.target, overrides=overrides)
            result_payload = {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "exit_code": EXIT_OK,
                "command": "targets",
                "target_count": len(cfgs),
                "targets": [
                    {
                        "target": c["target"],
                        "queue_dir": c["queue_dir"],
                        "lenovo_checkout": c["lenovo_checkout"],
                        "worker_config": c["worker_config"],
                        "worker_state_dir": c["worker_state_dir"],
                    }
                    for c in cfgs
                ],
                "next_actions": [],
            }
        elif command == "diagnose":
            via_name = getattr(args, "via", None)
            if via_name:
                if getattr(args, "all_targets", False):
                    raise TLanError(
                        "via_with_all_targets",
                        "Pass --target <name> (not --all-targets) when using --via",
                        exit_code=EXIT_INVALID,
                    )
                cfg = resolve_target_config(config_path=args.config, target=args.target, overrides=overrides)
                via_ov = {k: overrides.get(k) for k in ("state_dir", "wait", "poll", "job_timeout", "max_output")}
                via_cfg = resolve_target_config(config_path=args.config, target=via_name, overrides=via_ov)
                via_store = StateStore(args.state_dir or via_cfg.get("state_dir"), target=via_cfg["target"])
                target_logged = cfg["target"]
                result_payload, exit_code = relay_diagnose(
                    cfg=cfg,
                    via_cfg=via_cfg,
                    via_store=via_store,
                    op_id=op_id,
                    state_dir_override=args.state_dir,
                )
            else:
                target_arg = None if getattr(args, "all_targets", False) else args.target
                cfgs = list_targets_config(config_path=args.config, target=target_arg, overrides=overrides)
                result_payload, exit_code = diagnose_targets(cfgs, state_dir_override=args.state_dir)
        else:
            cfg = resolve_target_config(config_path=args.config, target=args.target, overrides=overrides)
            target_logged = cfg["target"]
            store = StateStore(args.state_dir or cfg.get("state_dir"), target=cfg["target"])
            via_name = getattr(args, "via", None)
            via_cfg = None
            via_store = None
            if via_name:
                via_ov = {k: overrides.get(k) for k in ("state_dir", "wait", "poll", "job_timeout", "max_output")}
                via_cfg = resolve_target_config(config_path=args.config, target=via_name, overrides=via_ov)
                via_store = StateStore(args.state_dir or via_cfg.get("state_dir"), target=via_cfg["target"])

            if command == "run":
                cmd_text = _read_command_text(args)
                result_payload, exit_code = run_short_job(
                    cfg=cfg,
                    store=store,
                    params={
                        "command": cmd_text,
                        "argv_json": args.argv_json,
                        "dialect": args.dialect or "powershell",
                        "cwd": args.cwd,
                        "expected_cwd": args.expected_cwd,
                        "timeout": args.timeout,
                        "return_files": args.return_file or [],
                        "claims": args.claim or [],
                    },
                    op_id=op_id,
                    plan=bool(args.plan),
                )
            elif command == "pipeline":
                result_payload, exit_code = run_pipeline(
                    cfg=cfg,
                    store=store,
                    steps_file=args.steps_file,
                    steps_json=args.steps_json,
                    op_id=op_id,
                    plan=bool(args.plan),
                )
            elif command == "status":
                if not op_id and not args.job_id:
                    raise TLanError("id_required", "status requires --op-id and/or --job-id", exit_code=EXIT_INVALID)
                result_payload, exit_code = inspect_status(cfg=cfg, store=store, op_id=op_id, job_id=args.job_id)
            elif command == "wait":
                result_payload, exit_code = wait_existing_job(
                    cfg=cfg, store=store, op_id=op_id, job_id=args.job_id, plan=bool(args.plan)
                )
            elif command == "recover":
                if via_cfg is not None and via_store is not None:
                    result_payload, exit_code = relay_recover(
                        cfg=cfg,
                        store=store,
                        via_cfg=via_cfg,
                        via_store=via_store,
                        op_id=op_id,
                        job_id=args.job_id,
                        plan=bool(args.plan),
                        settle_crash=bool(args.settle_crash),
                    )
                else:
                    result_payload, exit_code = recover_target_operation(
                        cfg=cfg,
                        store=store,
                        op_id=op_id,
                        job_id=args.job_id,
                        plan=bool(args.plan),
                        settle_crash=bool(args.settle_crash),
                    )
            elif command == "worker-start":
                if via_cfg is not None and via_store is not None:
                    result_payload, exit_code = relay_worker_start(
                        cfg=cfg,
                        via_cfg=via_cfg,
                        via_store=via_store,
                        op_id=op_id,
                        plan=bool(args.plan),
                    )
                else:
                    result_payload, exit_code = start_target_worker(cfg=cfg, plan=bool(args.plan))
            elif command == "canary":
                result_payload, exit_code = run_canary(
                    cfg=cfg, store=store, op_id=op_id, plan=bool(args.plan), dialect=args.dialect or "powershell"
                )
            elif command == "worker-verify":
                if via_cfg is not None and via_store is not None:
                    result_payload, exit_code = relay_worker_verify(
                        cfg=cfg,
                        store=store,
                        via_cfg=via_cfg,
                        via_store=via_store,
                        op_id=op_id,
                        plan=bool(args.plan),
                        dialect=args.dialect or "powershell",
                    )
                else:
                    result_payload, exit_code = verify_worker_and_queue(
                        cfg=cfg, store=store, op_id=op_id, plan=bool(args.plan), dialect=args.dialect or "powershell"
                    )

            job_id_logged = result_payload.get("job_id") or job_id_logged
            if result_payload.get("op_id"):
                op_id = result_payload["op_id"]
    except TLanError as exc:
        error_code = exc.code
        error_reason = exc.log_reason
        exit_code = exc.exit_code
        result_payload = {"schema": SCHEMA_VERSION, "op_id": op_id, "target": target_logged, "command": command, **exc.to_dict()}
        if "resubmit_performed" in exc.details:
            result_payload["resubmit_performed"] = exc.details["resubmit_performed"]

    if exit_code != 0 and not error_code:
        worker_outcome = ((result_payload.get("result") or {}).get("classification") or {}).get("outcome")
        if result_payload.get("mac_verified") and worker_outcome in ("worker_timeout", "worker_failure", "truncated", "unknown_status"):
            error_code = worker_outcome
        elif isinstance(result_payload.get("error"), dict):
            error_code = result_payload["error"].get("code")
            error_reason = result_payload["error"].get("message")
        elif result_payload.get("recovery_action"):
            error_code = str(result_payload["recovery_action"])
            error_reason = str(result_payload.get("detail") or result_payload["recovery_action"])
        elif result_payload.get("isolation_conflicts"):
            error_code = "isolation_conflict"
            error_reason = f"Isolation conflicts detected: {len(result_payload['isolation_conflicts'])}"
        elif result_payload.get("status"):
            error_code = f"job_{result_payload['status']}"
            error_reason = f"Command '{command}' returned status {result_payload['status']} (exit {exit_code})"
        else:
            error_code = "command_failed"
            error_reason = f"Command '{command}' exited with code {exit_code}"

    log_event(
        op_id=op_id,
        command=command,
        target=target_logged,
        status="ok" if exit_code == 0 else "error",
        exit_code=exit_code,
        duration_ms=int((time.monotonic() - started) * 1000),
        error_code=error_code,
        error_reason=error_reason,
        job_id=job_id_logged,
        args={
            "argv": redact_cli_argv(argv),
            "plan": bool(args.plan),
            "dialect": getattr(args, "dialect", None),
            "via": getattr(args, "via", None),
        },
        log_path=args.log_file,
    )
    _bind_readback_options(result_payload, args)
    print(_dump_json(result_payload))
    return exit_code
