#!/usr/bin/env python3
"""Shared routing guard state and CLI for temporary routing exceptions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

VALID_SERVICES = ("gitlab", "jira")
STATE_FILENAME = "disabled_commands.json"
AUDIT_FILENAME = "audit.jsonl"


def _state_dir() -> Path:
    override = os.environ.get("T_ROUTING_STATE_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".t-routing"


def _command_digest(service: str, command: str) -> str:
    payload = f"{service}\0{command}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load_disabled_digests(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    entries = data.get("disabled", [])
    if not isinstance(entries, list):
        return set()
    return {str(item) for item in entries if isinstance(item, str) and item}


def _save_disabled_digests(state_path: Path, digests: set[str]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"disabled": sorted(digests)}
    tmp_path = state_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


def _append_audit(
    audit_path: Path,
    *,
    action: str,
    service: str,
    digest: str,
    user_authorized: bool | None = None,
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
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def is_disabled(service: str, raw_command: str) -> bool:
    """Return True if exact (service, raw_command) is currently disabled."""
    if not service or not raw_command:
        return False
    state_path = _state_dir() / STATE_FILENAME
    digests = _load_disabled_digests(state_path)
    return _command_digest(service, raw_command) in digests


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="routing",
        description="Manage shared temporary routing guard exceptions.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    disable_p = subparsers.add_parser("disable", help="Disable routing guard for an exact command.")
    disable_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    disable_p.add_argument("--command", required=True)
    disable_p.add_argument("--user-authorized", action="store_true", default=False)

    enable_p = subparsers.add_parser("enable", help="Re-enable routing guard for an exact command.")
    enable_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    enable_p.add_argument("--command", required=True)

    status_p = subparsers.add_parser("status", help="Check routing guard status for an exact command.")
    status_p.add_argument("--service", required=True, choices=VALID_SERVICES)
    status_p.add_argument("--command", required=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint; argv excludes the leading 'routing' command."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not args.command:
        print(json.dumps({"error": "command must not be empty"}), file=sys.stderr)
        return 2

    base_dir = _state_dir()
    state_path = base_dir / STATE_FILENAME
    audit_path = base_dir / AUDIT_FILENAME
    digest = _command_digest(args.service, args.command)

    if args.subcommand == "disable":
        if not args.user_authorized:
            print(
                json.dumps({"error": "--user-authorized is required to disable routing guard"}),
                file=sys.stderr,
            )
            return 2
        digests = _load_disabled_digests(state_path)
        digests.add(digest)
        _save_disabled_digests(state_path, digests)
        _append_audit(
            audit_path,
            action="disable",
            service=args.service,
            digest=digest,
            user_authorized=True,
        )
        print(json.dumps({"service": args.service, "disabled": True, "protected": False}))
        return 0

    if args.subcommand == "enable":
        digests = _load_disabled_digests(state_path)
        digests.discard(digest)
        _save_disabled_digests(state_path, digests)
        _append_audit(
            audit_path,
            action="enable",
            service=args.service,
            digest=digest,
        )
        print(json.dumps({"service": args.service, "disabled": False, "protected": True}))
        return 0

    if args.subcommand == "status":
        disabled = is_disabled(args.service, args.command)
        print(
            json.dumps(
                {
                    "service": args.service,
                    "disabled": disabled,
                    "protected": not disabled,
                }
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
