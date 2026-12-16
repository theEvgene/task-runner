"""Unified CLI dispatcher for t-gitlab (local, lenovo-local, and Dell signed bridge modes)."""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .bridge_runner import execute_via_bridge
from .apply_commit import local_input, prepare_once, publish_prepared, signed_source
from .apply_source_import import acquire_source
from .core_source_identity import source_identity
from .cli_exec import bridge_cfg_from_args, execute_local, execute_resume, resolve_mode, resolve_shared_dell_dir
from .core_merge import MERGE_ATTEMPT_PHASE
from .core_read import read_chunk_cmd
from .evals import run_evals
from .gitlab_client import GitLabClient
from .logging_jsonl import default_log_path, log_event
from .models import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    validate_op_id,
)
from .spec import COMMAND_SPECS, COMMON_OPTIONS, get_command_spec, render_human_help, render_json_help, render_workflows
from .bridge_route import ROUTE_ERRORS, prepare_cli_route, public_cli_result, replay_route
from .state import StateStore, completed_result, discussion_request_intact, generate_op_id
from .validate import extract_and_validate_params
from .validate_result import build_validate_result

_STATUS_FIELDS = (
    "op_id",
    "command",
    "mode",
    "status",
    "exit_code",
    "target",
    "bridge_target",
    "job_id",
    "reconcile_job_id",
    "error_code",
    "terminal_outcome",
    "original_could_run",
    "created_at",
    "updated_at",
    "result_summary",
    "lan_job_status",
    "ci_monitor",
    "last_ci_observation",
    "transport",
)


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
        elif otype == "integer":
            kwargs["type"] = int
        elif otype == "float":
            kwargs["type"] = float
        else:
            if opt.get("repeatable"):
                kwargs["action"] = "append"
            if opt.get("choices"):
                kwargs["choices"] = tuple(opt["choices"])
            if "default" in opt:
                kwargs["default"] = opt["default"]
        parser.add_argument(name, **kwargs)


class _CliParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # The dispatcher returns a structured error. argparse's default echoes user input.
        self.exit(EXIT_INVALID)


def _build_parser(command: str | None = None, target_command: str | None = None) -> argparse.ArgumentParser:
    """Derive CLI parser options directly from spec.py (union or strict per-command)."""
    parser = _CliParser(prog="t-gitlab", add_help=False, allow_abbrev=False)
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

    parser.add_argument("command", nargs="?")
    if command in (None, "auto-merge") or (command == "validate" and target_command == "auto-merge"):
        parser.add_argument("action", nargs="?")
    return parser


def _emit_cli_parse_error(argv: list[str] | None, started: float, exit_val: int, message: str) -> int:
    op_id = generate_op_id("cli")
    log_options = _CliParser(add_help=False, allow_abbrev=False)
    log_options.add_argument("--log-file", nargs="?", action="append", default=[])
    parsed, _ = log_options.parse_known_args(argv or [])
    log_path = next((path for path in reversed(parsed.log_file) if path is not None), None)
    log_event(
        op_id=op_id,
        command=next((token for token in (argv or []) if get_command_spec(token)), "cli"),
        mode="auto",
        status="ok" if exit_val == 0 else "error",
        exit_code=exit_val,
        duration_ms=int((time.monotonic() - started) * 1000),
        error_code="invalid_cli_args" if exit_val != 0 else None,
        args={},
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


def main(argv: list[str] | None = None, *, client: GitLabClient | None = None) -> int:
    started = time.monotonic()
    if argv is None:
        argv = sys.argv[1:]
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
        return _emit_cli_parse_error(argv, started, EXIT_INVALID if code != 0 else EXIT_OK, "Invalid CLI arguments")

    if args.help or not args.command:
        unknown_help = bool(args.command and get_command_spec(args.command) is None)
        exit_code = EXIT_INVALID if unknown_help else EXIT_OK
        path = str(default_log_path(args.log_file))
        if args.json:
            help_payload = render_json_help(args.command)
            if not args.command:
                help_payload["log_file"] = path
            print(_dump_json(help_payload))
        else:
            help_text = render_human_help(args.command)
            if not args.command:
                encoded_path = base64.b64encode(path.encode("utf-8")).decode("ascii")
                help_text += f"\n\nLocal call log: {path}\n" + (
                    f"PowerShell: $log = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded_path}')); "
                    "if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding utf8 -Tail 20 } else { 'No log yet' }"
                )
            print(help_text)
        log_event(op_id=generate_op_id("cli"), command=args.command if not unknown_help and args.command else "cli",
                  mode="auto", status="ok" if exit_code == EXIT_OK else "error", exit_code=exit_code,
                  duration_ms=int((time.monotonic() - started) * 1000),
                  error_code="unknown_command" if unknown_help else None, log_path=args.log_file)
        return exit_code

    command = args.command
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
            args={},
            log_path=args.log_file,
        )
        print(_dump_json({"schema": SCHEMA_VERSION, "op_id": op_id, "command": command, **op_err.to_dict()}))
        return op_err.exit_code

    active_client = client or GitLabClient()
    result_payload: dict[str, Any] = {}
    exit_code = EXIT_OK
    error_code: str | None = None
    job_id_logged: str | None = None
    target_logged: str | None = getattr(args, "url", None) or getattr(args, "project", None)
    logged_args: dict[str, Any] = {}
    named_cfg: dict[str, Any] | None = None

    try:
        if cmd_spec is None:
            raise TGitlabError("unknown_command", f"Unknown command: {command}", exit_code=EXIT_INVALID)
        if args.plan and not cmd_spec.get("supports_plan"):
            raise TGitlabError(
                "plan_unsupported",
                f"--plan/--dry-run is not supported for '{command}'; use it only on GitLab read/write commands",
                exit_code=EXIT_INVALID,
            )
        if command == "workflows":
            result_payload = render_workflows()
            exit_code = EXIT_OK
        else:
            params = extract_and_validate_params(command, args)
            named_cfg = prepare_cli_route(args, store, op_id, command, params, mode=mode, client_override=client)
            logged_args = dict(params)
            logged_url = params.get("url")
            if isinstance(logged_url, list):
                logged_url = logged_url[0] if logged_url else None
            target_logged = logged_url or params.get("project") or target_logged

            if command == "validate":
                compact_vp, next_act = build_validate_result(
                    params["target_command"], params["validated_params"], args, store.dir
                )
                replay_route(next_act, args, named_cfg)
                params = {"target_command": params["target_command"], "validated_params": compact_vp}
                logged_args = dict(params)
                result_payload = {
                    "schema": SCHEMA_VERSION,
                    "ok": True,
                    "command": "validate",
                    **params,
                    "next_actions": build_next_actions([next_act]),
                }
            elif command == "remediate-mr":
                from .remediation_dispatch import dispatch_remediation
                result_payload, exit_code = dispatch_remediation(params, args, store, op_id, mode, active_client, client)
            elif command == "apply-commit" and args.plan:
                binding = local_input(Path.cwd(), params["url"], params["commit"])
                result_payload = {"schema": SCHEMA_VERSION, "ok": True, "command": command,
                                  "op_id": op_id, "planned": True, "mr_url": binding["url"],
                                  "inputCommit": binding["inputCommit"], "next_actions": []}
            elif command == "apply-commit":
                if args.mode == "lenovo-local":
                    raise TGitlabError("dell_required", "Run apply-commit in the Dell project checkout", exit_code=EXIT_INVALID)
                def read_source():
                    if mode == "bridge" and client is None:
                        return signed_source((named_cfg or bridge_cfg_from_args(args)), store, params["url"])
                    else:
                        payload, code = source_identity(active_client, params["url"])
                    if code != EXIT_OK or not payload.get("ok"):
                        raise TGitlabError("source_identity_unproven", "Source identity could not be proven", exit_code=code or EXIT_INVALID)
                    return payload
                def acquire_head(binding, identity, directory):
                    try:
                        return acquire_source((named_cfg or bridge_cfg_from_args(args)), binding, identity, directory)
                    except (OSError, ValueError, RuntimeError) as error:
                        raise TGitlabError("source_import_unverified", "Could not verify the signed source import",
                                           exit_code=EXIT_UNKNOWN, hint="Retry this operation with the same --op-id") from error
                result_payload = prepare_once(store, op_id, Path.cwd(), params["url"], params["commit"],
                                              read_source, acquire_head, cfg=named_cfg)
                result_payload, exit_code = publish_prepared(store, op_id, (named_cfg or bridge_cfg_from_args(args)), read_source)
            elif command == "eval":
                result_payload, exit_code = run_evals(baseline_path=params.get("baseline"), metrics_out=params.get("metrics_out"))
            elif command == "status":
                rec = store.get_operation(params["op_id"])
                if rec is None:
                    raise TGitlabError("op_not_found", f"No saved operation for --op-id {params['op_id']}", exit_code=EXIT_INVALID)
                if not discussion_request_intact(rec):
                    raise TGitlabError("op_id_request_mismatch", "Saved discussion request does not match its digest", exit_code=EXIT_INVALID)
                compact_op = {k: rec[k] for k in _STATUS_FIELDS if k in rec}
                st = rec.get("status")
                if st == "completed" and rec.get("command") == "reply":
                    try:
                        completed_result(rec)
                    except (TGitlabError, KeyError, TypeError):
                        st = "unknown"
                        compact_op["status"] = st
                term = rec.get("terminal_outcome")
                is_refused = (st == "blocked") or (st == "failed" and term in ("refused", "blocked"))
                result_payload = {
                    "schema": SCHEMA_VERSION,
                    "ok": st == "completed",
                    "command": "status",
                    "operation": compact_op,
                    "next_actions": build_next_actions(
                        []
                        if (st == "completed" or is_refused)
                        else [
                            {
                                "kind": "resume",
                                "command": f"t-gitlab resume --op-id {params['op_id']}",
                                "reason": "Reconcile operation",
                                "args": {"op_id": params["op_id"]},
                            }
                        ]
                    ),
                }
                if st == "completed":
                    exit_code = EXIT_OK
                elif is_refused:
                    exit_code = int(rec.get("exit_code") or (rec.get("result_summary") or {}).get("exit_code") or EXIT_BLOCKED)
                else:
                    exit_code = EXIT_UNKNOWN
            elif command == "resume" and (store.get_operation(params["op_id"]) or {}).get("command") == "remediate-mr":
                from .remediation_dispatch import dispatch_remediation
                saved = store.get_operation(params["op_id"])
                result_payload, exit_code = dispatch_remediation(saved["params"], args, store, params["op_id"], mode, active_client, client)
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
                shared_dell = named_cfg.get("shared_dell_dir") if named_cfg else resolve_shared_dell_dir(args)
                chunk_dir = args.chunk_dir or (str(Path(shared_dell) / "t-gitlab-chunks") if shared_dell else None)
                try:
                    result_payload, exit_code = read_chunk_cmd(handle=params["handle"], chunk=params["chunk"], chunk_dir=chunk_dir)
                except TGitlabError as chunk_err:
                    if mode == "bridge" and chunk_err.code == "chunk_handle_not_found":
                        result_payload, exit_code = execute_via_bridge(
                            command="read-chunk", params=params, cfg=(named_cfg or bridge_cfg_from_args(args)), store=store, op_id=op_id
                        )
                    else:
                        raise
            elif command == "auto-merge" and args.plan:
                result_payload = {
                    "schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": command,
                    "action": params["action"], "op_id": op_id, "mode": mode,
                    "validated_params": params, "next_actions": [],
                }
                exit_code = EXIT_OK
            elif args.plan:
                if command in ("overview", "diff", "discussions", "job-log", "job-artifacts", "source-identity", "mr-summary", "ci-wait", "remediation-overview"):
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
                    command=command, params=params, cfg=(named_cfg or bridge_cfg_from_args(args)), store=store, op_id=op_id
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
        if exc.code not in skip_codes | ROUTE_ERRORS and command not in ("status", "resume", "validate", "eval", "read-chunk", "workflows"):
            try:
                def _on_error(cur: dict[str, Any] | None) -> dict[str, Any] | None:
                    if cur and cur.get("status") in ("completed", "failed", "blocked"):
                        return None
                    if exit_code in (EXIT_UNKNOWN_MUTATION, EXIT_UNKNOWN):
                        base = dict(cur or {"command": command, "mode": mode})
                        base["status"] = "unknown"
                        base["error_code"] = exc.code
                        return base
                    if cur is not None and cur.get("status") == "in_progress":
                        # One PUT was already attempted; never let a later error
                        # downgrade it to a resendable "blocked" state.
                        attempted = (cur.get("pre_write") or {}).get("mutation_phase") == MERGE_ATTEMPT_PHASE
                        return {
                            **cur,
                            "status": "unknown" if command == "merge-mr" and attempted else "blocked",
                            "error_code": exc.code,
                            "exit_code": exit_code,
                            "terminal_outcome": None if command == "merge-mr" and attempted else "blocked",
                            "original_could_run": False if command == "merge-mr" and attempted else cur.get("original_could_run"),
                            "result": result_payload,
                        }
                    return None

                store.transition(op_id, _on_error)
            except TGitlabError:
                pass

    result_payload, route_target = public_cli_result(result_payload, args, store, op_id, named_cfg)
    if route_target:
        logged_args["bridge_target"] = target_logged = route_target
        job_id_logged = result_payload.get("job_id") or job_id_logged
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
    print(_dump_json(result_payload))
    return exit_code
