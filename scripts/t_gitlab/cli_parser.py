"""CLI argument parser derived directly from the command specification."""

from __future__ import annotations

import argparse
from typing import Any

from .models import EXIT_INVALID
from .spec import COMMAND_SPECS, COMMON_OPTIONS, get_command_spec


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
