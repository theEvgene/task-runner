#!/usr/bin/env python3
"""Shared routing guard state and CLI for temporary routing exceptions."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

VALID_SERVICES = ("gitlab", "jira")
DEFAULT_MINUTES = 10
MAX_MINUTES = 1440
STATE_FILENAME = "disabled_commands.json"
LOCK_FILENAME = "disabled_commands.lock"
AUDIT_FILENAME = "audit.jsonl"


def _state_dir() -> Path:
    override = os.environ.get("T_ROUTING_STATE_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".t-routing"


def _command_digest(service: str, command: str) -> str:
    payload = f"{service}\0{command}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load_disabled_map(state_path: Path) -> dict[str, float]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("disabled", {})
    if not isinstance(entries, dict):
        return {}
    max_expires = time.time() + (MAX_MINUTES * 60)
    result: dict[str, float] = {}
    for k, v in entries.items():
        if not (isinstance(k, str) and k):
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        try:
            val = float(v)
        except (OverflowError, TypeError, ValueError):
            continue
        if not math.isfinite(val) or val > max_expires:
            continue
        result[k] = val
    return result


def _save_disabled_map(state_path: Path, disabled: dict[str, float]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"disabled": dict(sorted(disabled.items()))}
    tmp_path = state_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


@contextmanager
def _state_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive interprocess lock for state read-modify-replace."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _append_audit(
    audit_path: Path,
    *,
    action: str,
    service: str,
    digest: str,
    user_authorized: bool | None = None,
    minutes: int | None = None,
    expires_at: float | None = None,
) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "service": service,
        "command_sha256": digest,
    }
    if user_authorized is not None:
        record["user_authorized"] = user_authorized
    if minutes is not None:
        record["minutes"] = minutes
    if expires_at is not None:
        record["expires_at"] = expires_at
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def is_disabled(service: str, raw_command: str) -> bool:
    """Return True if exact (service, raw_command) is currently disabled and unexpired."""
    if not service or not raw_command:
        return False
    state_path = _state_dir() / STATE_FILENAME
    disabled = _load_disabled_map(state_path)
    expires_at = disabled.get(_command_digest(service, raw_command))
    if expires_at is None:
        return False
    return time.time() < expires_at


def _help_json() -> dict[str, object]:
    return {
        "schema": "routing-guard-cli/1",
        "prog": "routing",
        "default_state": "protected",
        "subcommands": {
            "disable": {
                "summary": "Temporarily disable routing guard for an exact command.",
                "options": {
                    "--service": {"required": True, "choices": list(VALID_SERVICES)},
                    "--command": {"required": True, "type": "string"},
                    "--minutes": {
                        "required": False,
                        "type": "integer",
                        "default": DEFAULT_MINUTES,
                        "min": 1,
                        "max": MAX_MINUTES,
                    },
                    "--user-authorized": {
                        "required": True,
                        "type": "flag",
                        "description": "Confirms DIRECT user request.",
                    },
                },
            },
            "enable": {
                "summary": "Re-enable routing guard for an exact command.",
                "options": {
                    "--service": {"required": True, "choices": list(VALID_SERVICES)},
                    "--command": {"required": True, "type": "string"},
                },
            },
            "status": {
                "summary": "Check routing guard status for an exact command.",
                "options": {
                    "--service": {"required": True, "choices": list(VALID_SERVICES)},
                    "--command": {"required": True, "type": "string"},
                },
            },
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="routing",
        description="Manage shared temporary routing guard exceptions (default protected).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON help.")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    disable_p = subparsers.add_parser("disable", help="Disable routing guard for an exact command.")
    disable_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    disable_p.add_argument("--command", required=True)
    disable_p.add_argument(
        "--minutes",
        type=int,
        default=DEFAULT_MINUTES,
        help=f"Expiry in minutes (1..{MAX_MINUTES}, default {DEFAULT_MINUTES}).",
    )
    disable_p.add_argument(
        "--user-authorized",
        action="store_true",
        default=False,
        help="Mandatory flag confirming DIRECT user request.",
    )

    enable_p = subparsers.add_parser("enable", help="Re-enable routing guard for an exact command.")
    enable_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    enable_p.add_argument("--command", required=True)

    status_p = subparsers.add_parser("status", help="Check routing guard status for an exact command.")
    status_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    status_p.add_argument("--command", required=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint; argv excludes the leading 'routing' command."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if ("--help" in raw_argv or "-h" in raw_argv) and "--json" in raw_argv:
        print(json.dumps(_help_json(), indent=2))
        return 0

    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not args.command:
        print(json.dumps({"error": "command must not be empty"}), file=sys.stderr)
        return 2

    base_dir = _state_dir()
    state_path = base_dir / STATE_FILENAME
    lock_path = base_dir / LOCK_FILENAME
    audit_path = base_dir / AUDIT_FILENAME
    digest = _command_digest(args.service, args.command)

    if args.subcommand == "disable":
        if not args.user_authorized:
            print(
                json.dumps(
                    {"error": "--user-authorized is required to confirm DIRECT user request"}
                ),
                file=sys.stderr,
            )
            return 2
        if args.minutes < 1 or args.minutes > MAX_MINUTES:
            print(
                json.dumps(
                    {"error": f"--minutes must be between 1 and {MAX_MINUTES}"}
                ),
                file=sys.stderr,
            )
            return 2
        expires_at = time.time() + (args.minutes * 60)
        try:
            _append_audit(
                audit_path,
                action="disable",
                service=args.service,
                digest=digest,
                user_authorized=True,
                minutes=args.minutes,
                expires_at=expires_at,
            )
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "error": "audit_write_failed",
                        "action": "disable",
                        "service": args.service,
                        "detail": type(exc).__name__,
                    }
                ),
                file=sys.stderr,
            )
            return 1
        try:
            with _state_lock(lock_path):
                disabled = _load_disabled_map(state_path)
                disabled[digest] = expires_at
                _save_disabled_map(state_path, disabled)
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "error": "state_lock_or_write_failed",
                        "action": "disable",
                        "service": args.service,
                        "detail": type(exc).__name__,
                    }
                ),
                file=sys.stderr,
            )
            return 1
        print(
            json.dumps(
                {
                    "service": args.service,
                    "disabled": True,
                    "protected": False,
                    "minutes": args.minutes,
                    "expires_at": expires_at,
                }
            )
        )
        return 0

    if args.subcommand == "enable":
        try:
            with _state_lock(lock_path):
                disabled = _load_disabled_map(state_path)
                disabled.pop(digest, None)
                _save_disabled_map(state_path, disabled)
        except OSError as exc:
            print(
                json.dumps(
                    {
                        "error": "state_lock_or_write_failed",
                        "action": "enable",
                        "service": args.service,
                        "detail": type(exc).__name__,
                    }
                ),
                file=sys.stderr,
            )
            return 1
        try:
            _append_audit(
                audit_path,
                action="enable",
                service=args.service,
                digest=digest,
            )
        except OSError:
            pass
        print(json.dumps({"service": args.service, "disabled": False, "protected": True}))
        return 0

    if args.subcommand == "status":
        is_off = is_disabled(args.service, args.command)
        print(
            json.dumps(
                {
                    "service": args.service,
                    "disabled": is_off,
                    "protected": not is_off,
                }
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
