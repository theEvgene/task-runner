"""Durable named transport ownership, separate from the GitLab request identity."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from .models import EXIT_INVALID, TGitlabError
from .state import compute_op_request_digest, operation_matches_request

ROUTE_ERRORS = frozenset({"bridge_target_conflict", "bridge_route_invalid", "bridge_route_unbound",
                          "target_requires_bridge", "target_not_found", "invalid_target", "bridge_target_invalid"})


def has_named_route(record: dict[str, Any] | None) -> bool:
    return record is not None and ("bridge_route" in record or "bridge_target" in record)


def _stored_route(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not has_named_route(record):
        return None
    route = record.get("bridge_route")
    if not isinstance(route, dict):
        raise TGitlabError("bridge_route_invalid", "The named operation has no complete saved route",
                           exit_code=EXIT_INVALID)
    return route


def check_operation_route(record: dict[str, Any] | None, cfg: dict[str, Any]) -> None:
    """Called under the owner's operation lock before key loading or side effects."""
    from .bridge_target import check_route
    if record is None:
        return
    saved = _stored_route(record)
    if saved is not None:
        check_route(cfg, saved)
    elif cfg.get("bridge_route") is not None:
        raise TGitlabError("bridge_route_unbound", "Existing operation has no proven named transport route",
                           exit_code=EXIT_INVALID,
                           hint="Recover the original operation through its original legacy configuration")


def route_fields(cfg: dict[str, Any]) -> dict[str, Any]:
    route = cfg.get("bridge_route")
    return {"bridge_route": copy.deepcopy(route), "bridge_target": cfg["bridge_target"]} if route is not None else {}


def named_config(args: Any, record: dict[str, Any] | None, *, mode: str,
                 client_override: Any = None) -> dict[str, Any] | None:
    if not getattr(args, "target", None) and not has_named_route(record):
        return None
    _stored_route(record)
    if mode != "bridge" or client_override is not None:
        raise TGitlabError("target_requires_bridge", "Named targets require the signed bridge transport",
                           exit_code=EXIT_INVALID)
    from .bridge_stage import bridge_cfg_from_args
    cfg = bridge_cfg_from_args(args, operation=record)
    check_operation_route(record, cfg)
    return cfg


def prepare_cli_route(args: Any, store: Any, op_id: str, command: str, params: dict[str, Any],
                      *, mode: str, client_override: Any = None) -> dict[str, Any] | None:
    """Resolve once; persist live parent routes before any child or staging write."""
    existing = store.get_operation(op_id)
    if not getattr(args, "target", None) and not has_named_route(existing):
        return None
    with store.operation_lock(op_id):
        existing = store.get_operation(op_id)
        cfg = named_config(args, existing, mode=mode, client_override=client_override)
        if cfg is None:
            return None
        offline = bool(args.plan) or command in {"validate", "status", "resume", "eval", "read-chunk"}
        if not offline and existing is None:
            store.upsert_operation(op_id, {
                "command": command, "mode": "bridge", "status": "routing", "params": params,
                "request_digest": compute_op_request_digest(command, params),
                "target": params.get("url") or params.get("project") or "", **route_fields(cfg),
            })
        elif not offline and command != "apply-commit" and not operation_matches_request(existing, command, params):
            raise TGitlabError("op_id_request_mismatch", "Operation belongs to a different GitLab request",
                               exit_code=EXIT_INVALID)
        return cfg


def public_result(result: dict[str, Any], cfg: dict[str, Any] | None) -> dict[str, Any]:
    if not cfg or not cfg.get("bridge_target"):
        return result
    result = dict(result)
    target = cfg["bridge_target"]
    if result.get("target") and result["target"] != target:
        result["operation_target"] = result["target"]
    result["target"] = target
    return result


def replay_route(action: dict[str, Any], args: Any, cfg: dict[str, Any] | None) -> None:
    if not cfg or not cfg.get("bridge_target"):
        return
    from .validate import ps_quote
    selected = {"target": cfg["bridge_target"]}
    for key in ("config", "state_dir"):
        value = getattr(args, key, None)
        if value is not None:
            selected[key] = str(Path(value).resolve())
    for key, value in selected.items():
        action["args"][key] = value
        action["command"] += f" --{key.replace('_', '-')} {ps_quote(value)}"


def _public_target(*values: Any) -> str | None:
    from t_lan.models import TLanError, validate_target_name
    for value in values:
        if isinstance(value, str):
            try:
                return validate_target_name(value)
            except TLanError:
                pass
    return None


def _job_id(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None


def public_cli_result(result: dict[str, Any], args: Any, store: Any, op_id: str,
                      cfg: dict[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    """Present only public route identity, including errors before cfg assignment."""
    try:
        record = store.get_operation(op_id) or {}
    except TGitlabError:
        record = {}
    saved = record.get("bridge_route")
    error = result.get("error")
    details = error.get("details") if isinstance(error, dict) else {}
    details = details if isinstance(details, dict) else {}
    target = _public_target(
        saved.get("target") if isinstance(saved, dict) else None,
        (cfg or {}).get("bridge_target"), record.get("bridge_target"),
        details.get("target") if isinstance(details, dict) else None, getattr(args, "target", None),
    )
    if target is None:
        return result, None
    out = public_result(result, {"bridge_target": target})
    out["op_id"] = op_id
    original_job = _job_id(record.get("job_id")) or _job_id(details.get("job_id"))
    if original_job:
        if out.get("job_id") and out["job_id"] != original_job:
            out.setdefault("reconcile_job_id", out["job_id"])
        out["job_id"] = original_job
    if _job_id(record.get("reconcile_job_id")):
        out["reconcile_job_id"] = record["reconcile_job_id"]
    if record.get("target") and "mr_url" not in out:
        out.setdefault("operation_target", record["target"])
    from .validate import ps_quote
    actions = []
    for source in out.get("next_actions", []):
        action = copy.deepcopy(source)
        if isinstance(action, dict) and str(action.get("command", "")).startswith("t-gitlab "):
            options = action.setdefault("args", {})
            same_operation = options.get("op_id") == op_id
            extra = {"target": target, "state_dir": str(store.dir.resolve())}
            if not same_operation and getattr(args, "config", None):
                extra["config"] = str(Path(args.config).resolve())
            for name, value in extra.items():
                if name not in options:
                    options[name] = value
                    action["command"] += f" --{name.replace('_', '-')} {ps_quote(value)}"
        actions.append(action)
    if "next_actions" in out:
        out["next_actions"] = actions
    return out, target
