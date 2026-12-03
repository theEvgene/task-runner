"""Offline parameter and safety validation without touching live queues or keys."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .models import EXIT_INVALID, TLanError, build_next_actions, validate_job_id, validate_target_name
from .packing import prepare_short_command
from .spec import get_command_spec


def _read_command_text(args: argparse.Namespace) -> str | None:
    cfile = getattr(args, "command_file", None)
    cmd = getattr(args, "command", None)
    sources = (cmd, cfile, getattr(args, "argv_json", None))
    if sum(value is not None for value in sources) > 1:
        raise TLanError(
            "mutually_exclusive_options",
            "Pass only one of --command, --command-file, or --argv-json",
            exit_code=EXIT_INVALID,
        )
    if cfile is not None:
        p = Path(str(cfile))
        if not p.is_file():
            raise TLanError("command_file_missing", f"Command file not found: {cfile}", exit_code=EXIT_INVALID)
        try:
            return p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise TLanError(
                "command_file_unreadable",
                f"Cannot read command file {cfile} as UTF-8: {exc}",
                exit_code=EXIT_INVALID,
                hint="Provide a valid UTF-8 command file or pass --command / --argv-json",
            ) from exc
    return cmd


def validate_command_offline(target_command: str, args: argparse.Namespace) -> dict[str, Any]:
    spec = get_command_spec(target_command)
    if spec is None or target_command not in ("run", "status", "wait"):
        raise TLanError("invalid_target_command", f"Cannot validate target command {target_command!r}", exit_code=EXIT_INVALID)
    target = validate_target_name(getattr(args, "target", None) or "default")

    if target_command == "run":
        cmd_text = _read_command_text(args)
        dialect = getattr(args, "dialect", None) or "powershell"
        timeout_raw = getattr(args, "timeout", None)
        if timeout_raw is None:
            timeout_raw = getattr(args, "job_timeout", None)
        timeout_s = 120 if timeout_raw is None else int(timeout_raw)
        prep = prepare_short_command(
            command=cmd_text,
            argv_json=getattr(args, "argv_json", None),
            dialect=dialect,
            timeout_seconds=timeout_s,
            target=target,
        )
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "command": "validate",
            "target_command": "run",
            "target": target,
            "validated": {"dialect": prep["dialect"], "transport_command": prep["transport_command"], "timeout": timeout_s},
            "next_actions": build_next_actions(
                [{"kind": "plan", "command": f"t-lan run --target {target} --plan ...", "reason": "Preview full target binding", "args": {"target": target}}]
            ),
        }

    jid = getattr(args, "job_id", None)
    oid = getattr(args, "op_id", None)
    if not jid and not oid:
        raise TLanError("id_required", f"{target_command} requires --op-id and/or --job-id", exit_code=EXIT_INVALID)
    clean_jid = validate_job_id(jid) if jid else None
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "validate",
        "target_command": target_command,
        "target": target,
        "validated": {"op_id": oid, "job_id": clean_jid},
        "next_actions": [],
    }
