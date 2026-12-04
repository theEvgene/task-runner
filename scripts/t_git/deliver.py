"""One consumer entry over the existing Dell-to-Lenovo delivery drivers.

Intents are explicit: `base` prepares the corporate base, `transfer` imports
a task branch without publishing it, and `branch` imports and pushes the
selected branch. MR creation stays with `t-gitlab`; this module never creates
or edits a merge request. Every command is built as an argv for an existing
driver in `scripts/dell_lan`; no transport or queue protocol is re-implemented.
"""

from __future__ import annotations

import secrets
import sys
from pathlib import Path
from typing import Any

from . import DELIVER_SCHEMA_VERSION
from .deliver_config import TOKEN_RE, load_config, resolve_selection, validate_config
from .deliver_steps import (build_base_steps, build_transfer_steps,
                            execute_base, execute_branch, execute_transfer)
from .errors import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitError, next_action
from .proc import Runner

__all__ = ["load_config", "validate_config", "resolve_selection", "deliver"]


def _planned(config: dict[str, Any], runner: Runner, token: str) -> list[dict[str, Any]]:
    intent = config["intent"]
    if intent == "base":
        return [{"stage": step["stage"], "argv": step["argv"]}
                for step in build_base_steps(config, runner, token)]
    if intent == "transfer":
        return build_transfer_steps(config, runner, token)
    resolve_selection(config, runner)
    receipt_dir = Path(str(config["receipt_dir"]))
    return [{"stage": "branch-publish",
             "argv": [sys.executable,
                      str(Path(__file__).resolve().parents[1] /
                          "dell_lan" / "branch_push.py"),
                      "--config",
                      str(receipt_dir / f"t-git-branch-config-{token}.json")]}]


def deliver(config_path: str | Path, *, runner: Runner,
            plan: bool = False) -> tuple[dict[str, Any], int]:
    config = validate_config(load_config(config_path))
    token = str(config.get("token") or "").lower()
    if token and not TOKEN_RE.fullmatch(token):
        raise TGitError("config-invalid", "token must be 16 lowercase hex")
    token = token or secrets.token_hex(8)
    if plan:
        return {"schema": DELIVER_SCHEMA_VERSION, "ok": True, "command": "deliver",
                "planned": True, "intent": config["intent"], "token": token,
                "steps": _planned(config, runner, token),
                "next_actions": []}, EXIT_OK
    if config["intent"] == "base":
        result = execute_base(config, runner, token)
    elif config["intent"] == "transfer":
        result = execute_transfer(config, runner, token)
    else:
        result = execute_branch(config, runner, token)
    exit_code = EXIT_OK
    if config["intent"] == "branch":
        code = int(result.get("exit") or 0)
        exit_code = code if code in (0, 1, 3) else EXIT_INVALID
    elif result.get("submitOutcome") == "unknown":
        exit_code = EXIT_UNKNOWN
    actions: list[dict[str, Any]] = []
    if config["intent"] == "branch" and result.get("published"):
        selection = result.get("selection") or {}
        actions.append(next_action(
            "publish_mr",
            f"t-gitlab create-mr --host {config.get('host', '')} "
            f"--project {config.get('project', '')} --source-branch "
            f"{config.get('branch', '')} --expected-sha "
            f"{selection.get('commit', config.get('commit', ''))}",
            "Create or update the MR only after a separate explicit request"))
    return {"schema": DELIVER_SCHEMA_VERSION, "ok": exit_code == EXIT_OK,
            "command": "deliver", "exit_code": exit_code,
            "intent": config["intent"], "token": token, **result,
            "next_actions": actions}, exit_code
