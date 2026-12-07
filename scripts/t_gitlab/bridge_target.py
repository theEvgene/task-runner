"""Whole named t-lan routes and immutable operation bindings; no key reads."""

from __future__ import annotations

import argparse
import math
import ntpath
import posixpath
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from t_lan.config import resolve_target_config
from t_lan.models import TLanError, validate_target_name

from .models import EXIT_INVALID, TGitlabError

ROUTE_SCHEMA = "t-gitlab/bridge-route/1"
PATH_FIELDS = (
    "queue_dir", "key_file", "lenovo_python", "lenovo_checkout",
    "shared_dell_dir", "shared_lenovo_dir",
)
OPTIONAL_PATHS = frozenset(("shared_dell_dir", "shared_lenovo_dir"))
IDENTITY_FIELDS = ("target", *PATH_FIELDS, "key_format", "job_timeout", "max_output")
ROUTE_FIELDS = (*IDENTITY_FIELDS, "wait", "poll")
CLI_FIELDS = {"queue_dir": "queue", **{field: field for field in IDENTITY_FIELDS if field != "queue_dir"}}


def _refuse(code: str, message: str, *, fields: list[str] | None = None, target: str | None = None) -> None:
    details: dict[str, Any] = {}
    if fields:
        details["conflicting_fields"] = fields
    if target is not None:
        details["target"] = target
    raise TGitlabError(code, message, exit_code=EXIT_INVALID, details=details)


def _target(value: Any) -> str:
    try:
        if not isinstance(value, str):
            raise TypeError
        return validate_target_name(value)
    except (TLanError, TypeError):
        _refuse("invalid_target", "Use a valid declared LAN target name.")


def _path_identity(value: Any) -> str:
    # Lenovo paths are remote strings. Never resolve a Windows path against a
    # Linux cwd (or a POSIX Lenovo path against a Dell Windows cwd).
    if not isinstance(value, str) or not value or any(char in value for char in "\0\r\n"):
        raise ValueError("invalid path")
    if PureWindowsPath(value).is_absolute():
        if ".." in PureWindowsPath(value).parts:
            raise ValueError("parent traversal is not a proven path alias")
        return ntpath.normcase(ntpath.normpath(value))
    if PurePosixPath(value).is_absolute():
        if ".." in PurePosixPath(value).parts:
            raise ValueError("parent traversal is not a proven path alias")
        return posixpath.normpath(value)
    raise ValueError("absolute path required")


def _validate_snapshot(route: Any) -> dict[str, Any]:
    if (not isinstance(route, dict) or set(route) != {"schema", *ROUTE_FIELDS}
            or route.get("schema") != ROUTE_SCHEMA):
        _refuse("bridge_route_invalid", "The saved LAN route is incomplete or invalid.")
    try:
        if _target(route["target"]) != route["target"]:
            raise ValueError
        for field in PATH_FIELDS:
            if route[field] is None and field in OPTIONAL_PATHS:
                continue
            _path_identity(route[field])
        if route["key_format"] not in ("raw", "base64"):
            raise ValueError
        for field, maximum in (("job_timeout", 600), ("max_output", 262144)):
            value = route[field]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError
        for field in ("wait", "poll"):
            value = route[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError
        if route["poll"] > route["wait"]:
            raise ValueError
    except (TGitlabError, TypeError, ValueError, OverflowError):
        _refuse("bridge_route_invalid", "The saved LAN route contains invalid fields.")
    return dict(route)


def _same(field: str, left: Any, right: Any) -> bool:
    if field in PATH_FIELDS:
        if left is None or right is None:
            return left is right
        try:
            return _path_identity(left) == _path_identity(right)
        except ValueError:
            return False
    return type(left) is type(right) and left == right


def route_snapshot(cfg: dict[str, Any]) -> dict[str, Any]:
    """Serialize only validated route settings; never persist key material."""
    return _validate_snapshot({
        "schema": ROUTE_SCHEMA, "target": cfg.get("bridge_target"),
        **{field: cfg.get(field) for field in ROUTE_FIELDS if field != "target"},
    })


def check_route(cfg: dict[str, Any], stored_route: Any) -> None:
    """Check the actual cfg, not just its marker, before cached reads or signing."""
    saved = _validate_snapshot(stored_route)
    candidate = route_snapshot(cfg)
    declared = _validate_snapshot(cfg.get("bridge_route"))
    conflicts = [field for field in IDENTITY_FIELDS
                 if not _same(field, candidate[field], saved[field])
                 or not _same(field, candidate[field], declared[field])]
    if conflicts:
        _refuse("bridge_target_conflict", "The operation is bound to a different LAN route.",
                fields=conflicts, target=saved["target"])


def _profile(args: argparse.Namespace, target: str) -> dict[str, Any]:
    try:
        cfg = resolve_target_config(
            config_path=getattr(args, "config", None), target=target,
            require_worker_checkout=True, require_declared_target=True,
        )
    except (TLanError, OSError, TypeError, ValueError, OverflowError) as error:
        code = getattr(error, "code", None)
        code = code if code in ("target_not_found", "invalid_target") else "bridge_target_invalid"
        _refuse(code, "The declared LAN target configuration is unavailable or invalid.", target=target)
    cfg["bridge_target"] = target
    try:
        return route_snapshot(cfg)
    except TGitlabError:
        _refuse("bridge_target_invalid", "The named LAN target requires complete absolute route settings.", target=target)


def _check_explicit(args: argparse.Namespace, route: dict[str, Any]) -> None:
    conflicts = []
    for field, option in CLI_FIELDS.items():
        value = getattr(args, option, None)
        if value is not None:
            if field == "target":
                value = _target(value)
            if not _same(field, value, route[field]):
                conflicts.append(field)
    if conflicts:
        _refuse("bridge_target_conflict", "Explicit options conflict with the selected LAN route.",
                fields=conflicts, target=route["target"])


def resolve_named_bridge_config(
    args: argparse.Namespace, *, stored_route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Use a complete declared profile or the original saved route, without merging defaults."""
    if stored_route is None:
        route = _profile(args, _target(getattr(args, "target", None)))
    else:
        route = _validate_snapshot(stored_route)
        _check_explicit(args, route)
        if getattr(args, "config", None) is not None:
            current = _profile(args, route["target"])
            differences = [field for field in IDENTITY_FIELDS if not _same(field, current[field], route[field])]
            if differences:
                _refuse("bridge_target_conflict", "The supplied configuration changes the saved LAN route.",
                        fields=differences, target=route["target"])
    _check_explicit(args, route)
    for field in ("wait", "poll"):
        value = getattr(args, field, None)
        if value is not None:
            route[field] = value
    route = _validate_snapshot(route)
    return {**{field: route[field] for field in ROUTE_FIELDS if field != "target"},
            "bridge_target": route["target"], "bridge_route": route}
