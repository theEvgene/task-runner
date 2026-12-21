"""t-git dispatcher: thin wrapper over compare, deliver, and deps-restore."""

from __future__ import annotations

import argparse
import base64
import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from . import compare as compare_cmd
from . import deps as deps_cmd
from . import deliver as deliver_cmd
from . import retain_source
from .evals import run_evals
from .errors import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, TGitError
from .logging_jsonl import default_log_path, log_event
from .proc import default_runner
from .spec import (COMMAND_SPECS, COMMON_OPTIONS, get_command_spec,
                   render_human_help, render_json_help, render_workflows)

SCRIPTS = Path(__file__).resolve().parents[1]


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(EXIT_INVALID)


def _options(parser: argparse.ArgumentParser, items: list[dict[str, Any]],
             seen: set[str]) -> None:
    for opt in items:
        name = str(opt["name"])
        if name in seen:
            continue
        seen.add(name)
        kind = opt.get("type", "string")
        kwargs: dict[str, Any] = {}
        if kind == "boolean":
            kwargs["action"] = "store_true"
        elif opt.get("choices"):
            kwargs["choices"] = tuple(opt["choices"])
        parser.add_argument(name, **kwargs)


def _parser(command: str | None = None) -> argparse.ArgumentParser:
    parser = _Parser(prog="t-git", add_help=False, allow_abbrev=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--json", action="store_true")
    seen: set[str] = {"-h", "--help", "--json", "--plan", "--dry-run"}
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")
    _options(parser, [{"name": "--log-file"}], seen)
    _options(parser, COMMON_OPTIONS, seen)
    if command is None:
        for spec in COMMAND_SPECS:
            _options(parser, spec.get("options") or [], seen)
    else:
        spec = get_command_spec(command)
        _options(parser, (spec or {}).get("options") or [], seen)
    parser.add_argument("command", nargs="?")
    return parser


def _op_id(command: str) -> str:
    return f"{command}-{secrets.token_hex(6)}"


def main(argv: list[str] | None = None, *, runner=None) -> int:
    started = time.monotonic()
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return _parse_error(argv, started, "Invalid CLI arguments")
    command = args.command
    log_path = args.log_file
    if args.help or not command:
        unknown = bool(command and get_command_spec(command) is None)
        code = EXIT_INVALID if unknown else EXIT_OK
        path = str(default_log_path(log_path))
        if args.json:
            payload = render_json_help(command)
            if not command:
                payload["log_file"] = path
            print(_dump(payload))
        else:
            text = render_human_help(command)
            if not command:
                encoded = base64.b64encode(path.encode("utf-8")).decode("ascii")
                text += (f"\n\nLocal call log: {path}\nPowerShell: $log = "
                         f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')); "
                         "if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log "
                         "-Encoding utf8 -Tail 20 } else { 'No log yet' }")
            print(text)
        log_event(op_id=_op_id("help"), command=command or "help", intent="help",
                  status="ok" if code == EXIT_OK else "error", exit_code=code,
                  duration_ms=int((time.monotonic() - started) * 1000),
                  error_code="unknown_command" if unknown else None, log_path=log_path)
        return code
    spec = get_command_spec(command)
    if spec is None:
        print(_dump({"schema": SCHEMA_VERSION, "ok": False, "exit_code": EXIT_INVALID,
                     "error": {"code": "unknown_command",
                               "message": f"Unknown command: {command}"},
                     "next_actions": []}))
        return EXIT_INVALID
    try:
        args = _parser(command).parse_args(argv)
    except SystemExit:
        return _parse_error(argv, started, f"Invalid options for '{command}'")
    if args.plan and not spec.get("supports_plan") and command != "deps-restore":
        return _refusal(command, started, log_path, "plan_unsupported",
                        "--plan/--dry-run is not supported for this command")
    op_id = getattr(args, "op_id", None) or _op_id(command)
    active_runner = runner or default_runner
    try:
        if command == "compare":
            common = _passthrough(args)
            repo = Path(args.repo) if getattr(args, "repo", None) else None
            payload, code = compare_cmd.compare(
                gitlab_url=args.gitlab_mr, github_url=args.github_pr,
                mapping_file=args.mapping_file, runner=active_runner,
                scripts_dir=SCRIPTS, repo=repo, common=common)
        elif command == "deliver":
            payload, code = deliver_cmd.deliver(args.config, runner=active_runner,
                                                plan=bool(args.plan))
        elif command == "deps-restore":
            payload, code = deps_cmd.restore(
                args.config, runner=active_runner, plan=bool(args.plan),
                verify_only=bool(getattr(args, "verify_only", False)))
        elif command == "sync-base":
            from .sync_base import run_sync
            if not getattr(args, "op_id", None):
                raise TGitError("missing_op_id", "sync-base requires a stable --op-id")
            payload, code = run_sync(args.config, op_id=op_id,
                                     state_dir=getattr(args, "state_dir", None),
                                     plan_sha256=getattr(args, "plan_sha256", None),
                                     plan_only=bool(args.plan),
                                     source_job_id=getattr(args, "source_job_id", None),
                                     runner=active_runner)
        elif command in {"sync-pair", "merge-pair"}:
            from .pair_adapter import run_pair
            if not getattr(args, "op_id", None):
                raise TGitError("missing_op_id", f"{command} requires a stable --op-id")
            payload, code = run_pair(command, config=args.config, op_id=op_id,
                                     state_dir=getattr(args, "state_dir", None),
                                     plan_sha256=getattr(args, "plan_sha256", None),
                                     plan_only=bool(args.plan), runner=active_runner)
        elif command == "retain-source":
            if not getattr(args, "op_id", None):
                raise TGitError("missing_op_id", "retain-source requires a stable --op-id")
            payload, code = retain_source.retain(
                retain_source.load_config(args.config), op_id=op_id, runner=active_runner,
                state_dir=getattr(args, "state_dir", None), plan=bool(args.plan))
        elif command == "stack-verify":
            from . import stack
            if not getattr(args, "artifact_dir", None) or not Path(args.artifact_dir).is_absolute():
                raise TGitError("invalid_artifact_dir", "stack-verify requires an absolute --artifact-dir")
            manifest = stack.verify_artifact(args.artifact_dir, getattr(args, "artifact_sha256", None))
            payload = {"schema": "t-git-stack/1", "ok": True, "command": command,
                       "artifact": manifest, "artifact_sha256": args.artifact_sha256,
                       "published": False, "preparation_only": True, "next_actions": []}
            if getattr(args, "pair_config_file", None):
                from .stack_pairs import linked_artifact
                payload.update(linked_artifact(manifest, args.artifact_sha256, args.pair_config_file, active_runner))
            code = EXIT_OK
        elif command == "stack-publish":
            from . import stack_publish
            intent = stack_publish.load_config(retain_source.load_config(args.config))
            if args.plan:
                payload = stack_publish.plan(intent, active_runner)
                code = EXIT_OK
            else:
                if not getattr(args, "op_id", None):
                    raise TGitError("missing_op_id",
                                    "stack-publish apply requires a stable --op-id")
                payload = stack_publish.publish(
                    intent, active_runner, op_id=op_id,
                    plan_sha256=getattr(args, "plan_sha256", None),
                    state_dir=getattr(args, "state_dir", None))
                code = payload["exit_code"]
        elif command in {"stack-inspect", "stack-prepare"}:
            from . import stack
            config = retain_source.load_config(args.config)
            if command == "stack-inspect":
                payload = stack.inspect(config)
                if getattr(args, "pair_config_file", None):
                    from .stack_pairs import linked_stack
                    payload.update(linked_stack(config, payload, args.pair_config_file, active_runner))
            elif args.plan:
                payload = stack.plan(config)
            else:
                if not getattr(args, "artifact_dir", None):
                    raise TGitError("missing_artifact_dir", "stack-prepare requires --artifact-dir")
                payload = stack.prepare(config, args.artifact_dir)
            code = EXIT_OK if payload.get("ok") else EXIT_BLOCKED
        elif command == "mirror-pr":
            from t_gitlab.models import TGitlabError, validate_op_id

            from . import mirror_pr, mirror_pr_adapter
            from .mirror_pr_model import MODE_DRAFT, MODE_READY_IF_CLEAN
            pr_value = getattr(args, "pr", None)
            config_path = getattr(args, "config", None)
            if not pr_value:
                raise TGitError("mirror-pr-pr-required",
                                "mirror-pr requires --pr <number|URL>",
                                exit_code=EXIT_INVALID)
            if not config_path:
                raise TGitError("mirror-pr-config-required",
                                "mirror-pr requires --config <ABS_CONFIG>",
                                exit_code=EXIT_INVALID)
            draft = bool(getattr(args, "draft", False))
            ready_if_clean = bool(getattr(args, "ready_if_clean", False))
            if draft and ready_if_clean:
                raise TGitError(
                    "mirror-pr-mode-conflict",
                    "--draft and --ready-if-clean are mutually exclusive",
                    exit_code=EXIT_INVALID)
            mode = MODE_READY_IF_CLEAN if ready_if_clean else MODE_DRAFT
            squash = bool(getattr(args, "squash", False))
            try:
                if validate_op_id(op_id) != op_id:
                    raise TGitError(
                        "invalid_op_id",
                        "--op-id must be exact, without surrounding whitespace",
                        exit_code=EXIT_INVALID)
            except TGitlabError as error:
                raise TGitError(error.code, error.message,
                                exit_code=EXIT_INVALID) from error
            adapter = mirror_pr_adapter.build_adapter(
                config_path, pr_value, active_runner)
            base_branch = getattr(adapter, "base_branch", None) or "master"
            payload, code = mirror_pr.run_mirror_pr(
                adapter, op_id=op_id, mode=mode, squash=squash,
                state_dir=getattr(args, "state_dir", None),
                base_branch=base_branch, plan_only=bool(args.plan))
        elif command == "eval":
            payload, code = run_evals(
                baseline_path=getattr(args, "baseline", None),
                metrics_out=getattr(args, "metrics_out", None))
        else:
            payload, code = render_workflows(), EXIT_OK
        payload.setdefault("op_id", op_id)
    except TGitError as error:
        code = error.exit_code
        payload = {"schema": SCHEMA_VERSION, "op_id": op_id, "command": command,
                   **error.to_dict()}
    except Exception as error:  # centralized, never a raw traceback or secret
        code = EXIT_BLOCKED
        payload = {"schema": SCHEMA_VERSION, "op_id": op_id, "command": command,
                   "ok": False, "exit_code": code,
                   "error": {"code": "internal_error",
                             "message": type(error).__name__, "hint": None,
                             "details": {}},
                   "next_actions": []}
    if command == "retain-source":
        payload = retain_source.cli_resume_actions(
            payload, config=args.config, op_id=op_id, state_dir=getattr(args, "state_dir", None))
    result_job_id = None
    if isinstance(payload, dict):
        result_job_id = payload.get("job_id") or payload.get("jobId")
        for holder_name in ("receipt", "lan_job_status", "result"):
            holder = payload.get(holder_name)
            if not result_job_id and isinstance(holder, dict):
                result_job_id = holder.get("jobId") or holder.get("job_id")
    log_event(op_id=op_id, command=command, intent=str(getattr(args, "intent", "") or
                                                      getattr(args, "mode", "") or command),
              status="ok" if code == EXIT_OK else "error", exit_code=code,
              duration_ms=int((time.monotonic() - started) * 1000),
              target=getattr(args, "github_pr", None) or getattr(args, "config", None),
              job_id=result_job_id, args=_log_args(args), log_path=log_path)
    print(_dump(payload))
    return code


def _passthrough(args: argparse.Namespace) -> list[str]:
    result: list[str] = []
    for name in ("mode", "queue", "key_file", "key_format", "lenovo_python",
                 "lenovo_checkout", "config", "chunk_dir"):
        value = getattr(args, name, None)
        if value:
            result += [f"--{name.replace('_', '-')}", str(value)]
    return result


def _log_args(args: argparse.Namespace) -> dict[str, Any]:
    keys = ("github_pr", "gitlab_mr", "mapping_file", "repo", "config",
            "plan", "verify_only")
    return {key: getattr(args, key) for key in keys if getattr(args, key, None) is not None}


def _parse_error(argv: list[str], started: float, message: str) -> int:
    op_id = _op_id("cli")
    print(_dump({"schema": SCHEMA_VERSION, "ok": False, "exit_code": EXIT_INVALID,
                 "op_id": op_id, "error": {"code": "invalid_cli_args", "message": message},
                 "next_actions": []}))
    log_event(op_id=op_id, command="cli", intent="cli", status="error",
              exit_code=EXIT_INVALID,
              duration_ms=int((time.monotonic() - started) * 1000),
              error_code="invalid_cli_args", args={})
    return EXIT_INVALID


def _refusal(command: str, started: float, log_path: str | None,
             code: str, message: str) -> int:
    op_id = _op_id(command)
    print(_dump({"schema": SCHEMA_VERSION, "ok": False, "exit_code": EXIT_INVALID,
                 "op_id": op_id, "command": command,
                 "error": {"code": code, "message": message, "hint": None, "details": {}},
                 "next_actions": []}))
    log_event(op_id=op_id, command=command, intent=command, status="error",
              exit_code=EXIT_INVALID,
              duration_ms=int((time.monotonic() - started) * 1000),
              error_code=code, log_path=log_path)
    return EXIT_INVALID
