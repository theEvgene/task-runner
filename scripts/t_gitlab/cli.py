"""Unified CLI dispatcher for t-gitlab (local, lenovo-local, and Dell signed bridge modes)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .bridge_runner import execute_via_bridge
from .cli_exec import bridge_cfg_from_args, execute_local, execute_resume, resolve_mode, resolve_shared_dell_dir
from .core_read import read_chunk_cmd
from .evals import run_evals
from .gitlab_client import GitLabClient
from .logging_jsonl import log_event
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    validate_op_id,
)
from .spec import COMMAND_SPECS, COMMON_OPTIONS, render_human_help, render_json_help, render_workflows
from .state import StateStore, generate_op_id
from .validate import extract_and_validate_params


def _build_parser() -> argparse.ArgumentParser:
    """Derive CLI parser options directly from spec.py (single source of truth)."""
    parser = argparse.ArgumentParser(prog="t-gitlab", add_help=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--json", action="store_true")

    seen: set[str] = {"-h", "--help", "--json", "--dry-run"}
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")
    seen.add("--plan")

    all_opts = [*COMMON_OPTIONS]
    for cmd_spec in COMMAND_SPECS:
        all_opts.extend(cmd_spec.get("options") or [])

    for opt in all_opts:
        name = str(opt["name"])
        if name in seen:
            continue
        seen.add(name)
        otype = opt.get("type", "string")
        kwargs: dict[str, Any] = {}
        if otype == "boolean":
            kwargs["action"] = "store_true"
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

    parser.add_argument("command", nargs="?")
    return parser


def _raw_argv_sanitized(argv: list[str] | None) -> dict[str, Any]:
    tokens = list(argv or [])
    cleaned: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("--body", "--title", "--description") and idx + 1 < len(tokens):
            cleaned.extend([tok, "<text>"])
            idx += 2
            continue
        cleaned.append(tok)
        idx += 1
    return {"raw_argv": cleaned}


def main(argv: list[str] | None = None, *, client: GitLabClient | None = None) -> int:
    started = time.monotonic()
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
        exit_val = EXIT_INVALID if code != 0 else EXIT_OK
        op_id = generate_op_id("cli")
        log_path: str | None = None
        if argv and "--log-file" in argv:
            i = argv.index("--log-file")
            if i + 1 < len(argv):
                log_path = argv[i + 1]
        log_event(
            op_id=op_id,
            command=argv[0] if argv and not str(argv[0]).startswith("-") else "cli",
            mode="auto",
            status="ok" if exit_val == 0 else "error",
            exit_code=exit_val,
            duration_ms=int((time.monotonic() - started) * 1000),
            error_code="invalid_cli_args" if exit_val != 0 else None,
            args=_raw_argv_sanitized(argv),
            log_path=log_path,
        )
        print(
            json.dumps(
                {
                    "schema": SCHEMA_VERSION,
                    "ok": False,
                    "exit_code": exit_val,
                    "op_id": op_id,
                    "error": {"code": "invalid_cli_args", "message": "Invalid CLI arguments"},
                }
            )
        )
        return exit_val

    if args.help or not args.command:
        print(json.dumps(render_json_help(args.command), ensure_ascii=True) if args.json else render_human_help(args.command))
        return EXIT_OK

    command = args.command
    if command == "workflows":
        print(json.dumps(render_workflows(), ensure_ascii=True))
        return EXIT_OK

    store = StateStore(args.state_dir)
    mode = resolve_mode(args)
    if client is not None and args.mode == "auto":
        mode = "lenovo-local"
    try:
        op_id = validate_op_id(args.op_id) if args.op_id else generate_op_id(command)
    except TGitlabError as op_err:
        op_id = generate_op_id("cli")
        log_event(
            op_id=op_id,
            command=command,
            mode=mode,
            status="error",
            exit_code=op_err.exit_code,
            duration_ms=int((time.monotonic() - started) * 1000),
            error_code=op_err.code,
            args=_raw_argv_sanitized(argv),
            log_path=args.log_file,
        )
        print(json.dumps({"schema": SCHEMA_VERSION, "op_id": op_id, "command": command, **op_err.to_dict()}, ensure_ascii=True))
        return op_err.exit_code

    active_client = client or GitLabClient()
    result_payload: dict[str, Any] = {}
    exit_code = EXIT_OK
    error_code: str | None = None
    job_id_logged: str | None = None
    target_logged: str | None = args.url or args.project
    logged_args: dict[str, Any] = _raw_argv_sanitized(argv)

    try:
        params = extract_and_validate_params(command, args)
        logged_args = dict(params)
        target_logged = params.get("url") or params.get("project") or target_logged

        if command == "validate":
            result_payload = {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "command": "validate",
                **params,
                "next_actions": build_next_actions(
                    [
                        {
                            "kind": params["target_command"],
                            "command": f"t-gitlab {params['target_command']} ...",
                            "reason": "Validated inputs",
                            "args": params["validated_params"],
                        }
                    ]
                ),
            }
        elif command == "eval":
            result_payload, exit_code = run_evals(baseline_path=params.get("baseline"), metrics_out=params.get("metrics_out"))
        elif command == "status":
            rec = store.get_operation(params["op_id"])
            if rec is None:
                raise TGitlabError("op_not_found", f"No saved operation for --op-id {params['op_id']}", exit_code=EXIT_INVALID)
            result_payload = {
                "schema": SCHEMA_VERSION,
                "ok": rec.get("status") == "completed",
                "command": "status",
                "operation": {k: v for k, v in rec.items() if k != "result"},
                "next_actions": build_next_actions(
                    [
                        {
                            "kind": "resume",
                            "command": f"t-gitlab resume --op-id {params['op_id']}",
                            "reason": "Reconcile operation",
                            "args": {"op_id": params["op_id"]},
                        }
                    ]
                    if rec.get("status") != "completed"
                    else []
                ),
            }
            exit_code = EXIT_OK if rec.get("status") == "completed" else EXIT_UNKNOWN
        elif command == "resume":
            result_payload, exit_code, job_id_logged = execute_resume(
                op_id=params["op_id"],
                args=args,
                store=store,
                active_client=active_client,
                client_override=client,
                mode=mode,
            )
        elif command == "read-chunk":
            shared_dell = resolve_shared_dell_dir(args)
            chunk_dir = args.chunk_dir or (str(Path(shared_dell) / "t-gitlab-chunks") if shared_dell else None)
            try:
                result_payload, exit_code = read_chunk_cmd(handle=params["handle"], chunk=params["chunk"], chunk_dir=chunk_dir)
            except TGitlabError as chunk_err:
                if mode == "bridge" and chunk_err.code == "chunk_handle_not_found":
                    result_payload, exit_code = execute_via_bridge(
                        command="read-chunk", params=params, cfg=bridge_cfg_from_args(args), store=store, op_id=op_id
                    )
                else:
                    raise
        elif args.plan:
            if command in ("overview", "diff", "discussions", "job-log"):
                result_payload = {
                    "schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": command,
                    "op_id": op_id, "mode": mode, "validated_params": params, "next_actions": [],
                }
                exit_code = EXIT_OK
            else:
                result_payload, exit_code = execute_local(command, params, active_client, args, store, op_id, mode)
                result_payload["op_id"] = op_id
        elif mode == "bridge" and client is None:
            result_payload, exit_code = execute_via_bridge(
                command=command, params=params, cfg=bridge_cfg_from_args(args), store=store, op_id=op_id
            )
            job_id_logged = result_payload.get("job_id")
        else:
            result_payload, exit_code = execute_local(command, params, active_client, args, store, op_id, mode)
            result_payload["op_id"] = op_id

    except TGitlabError as exc:
        error_code = exc.code
        exit_code = exc.exit_code
        result_payload = {"schema": SCHEMA_VERSION, "op_id": op_id, "command": command, **exc.to_dict()}
        skip_codes = {
            "state_unreadable",
            "state_malformed",
            "state_unwritable",
            "state_lock_error",
            "op_id_request_mismatch",
            "op_id_terminal_failure",
            "op_id_unknown_in_flight",
        }
        if exc.code not in skip_codes and command not in ("status", "resume", "validate", "eval", "read-chunk", "workflows"):
            try:
                def _on_error(cur: dict[str, Any] | None) -> dict[str, Any] | None:
                    if cur and cur.get("status") in ("completed", "failed"):
                        return None
                    if exit_code in (EXIT_UNKNOWN_MUTATION, EXIT_UNKNOWN):
                        base = dict(cur or {"command": command, "mode": mode})
                        base["status"] = "unknown"
                        base["error_code"] = exc.code
                        return base
                    if cur is not None and cur.get("status") == "in_progress":
                        return {**cur, "status": "blocked", "error_code": exc.code}
                    return None

                store.transition(op_id, _on_error)
            except TGitlabError:
                pass

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log_event(
        op_id=op_id,
        command=command,
        mode=mode,
        status="ok" if exit_code == 0 else "error",
        exit_code=exit_code,
        duration_ms=elapsed_ms,
        target=target_logged,
        error_code=error_code,
        job_id=job_id_logged,
        args=logged_args,
        log_path=args.log_file,
    )
    print(json.dumps(result_payload, ensure_ascii=True))
    return exit_code
