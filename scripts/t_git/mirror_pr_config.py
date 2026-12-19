"""Fail-closed configuration validation for t-git mirror-pr.

All local inputs, mapping proofs, route declarations and owned-delivery
settings are validated before an adapter can issue a provider or runner call.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from t_gitlab.bridge_target import resolve_named_bridge_config
from t_gitlab.models import TGitlabError

from .errors import EXIT_INVALID, TGitError
from .mirror_pr_source import PINS as FIRST_IMPORT_PINS
from .pair_contract import digest
from .pair_core import PairError
from .readers import parse_github_url, parse_gitlab_url

SCHEMA = "t-git-mirror-pr-config/1"
_HOST = re.compile(r"[A-Za-z0-9.-]+")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REMOTE = re.compile(
    r"https://([A-Za-z0-9.-]+(?::[0-9]{1,5})?)/"
    r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)(?:\.git)?\Z")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DIGEST = re.compile(r"[0-9a-fA-F]{64}\Z")


def _fail(code: str, message: str, *, exit_code: int = EXIT_INVALID,
          **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


def _absolute(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        _fail("mirror-pr-config-invalid", f"{field} must be an absolute path", field=field)
    return str(Path(value).resolve())


def sha256_file(path: str) -> str:
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        _fail("mirror-pr-config-unreadable", f"Cannot read {Path(path).name}",
              reason=type(error).__name__)
    if len(data) > 1024 * 1024:
        _fail("mirror-pr-config-invalid", "Config/mapping file is too large")
    return hashlib.sha256(data).hexdigest()


def resolve_pr_url(value: Any, github_host: str, github_repo: str) -> str:
    """Turn ``--pr <number|URL>`` into the exact canonical GitHub PR URL."""

    text = str(value or "").strip()
    if re.fullmatch(r"[1-9][0-9]*", text):
        return f"https://{github_host}/{github_repo}/pull/{int(text)}"
    if not text:
        _fail("mirror-pr-pr-required", "--pr requires a PR number or https PR URL")
    try:
        ident = parse_github_url(text)
    except TGitError as error:
        raise TGitError("mirror-pr-pr-invalid", error.message,
                        exit_code=EXIT_INVALID) from error
    if ident["host"] != github_host or ident["repo"].lower() != github_repo.lower():
        _fail("mirror-pr-pr-mismatch",
              "PR URL does not belong to the configured private mirror repository",
              expected_repo=github_repo, observed_repo=ident["repo"],
              expected_host=github_host, observed_host=ident["host"])
    return ident["url"]


def resolve_route(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return resolve_named_bridge_config(SimpleNamespace(
            config=config["bridge_config"], target=config["bridge_target"]))
    except (TGitlabError, PairError) as error:
        _fail("mirror-pr-route-invalid", "Declared LAN route is unavailable",
              reason=str(getattr(error, "code", "") or "route_invalid"))


def load_config(path: Any, pr_url: str) -> tuple[dict[str, Any], dict[str, str]]:
    cfg_path = _absolute(path, "--config")
    raw = sha256_file(cfg_path)
    try:
        config = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as error:
        _fail("mirror-pr-config-invalid", "mirror-pr config is not readable JSON",
              reason=type(error).__name__)
    required = {"schema", "github_host", "github_repo", "gitlab_remote",
                "mapping_file", "repo", "bridge_config", "bridge_target", "delivery"}
    optional = {"base_branch", "github_remote", "gitlab_mr_url", "gitlab_state_dir",
                "first_import"}
    if (not isinstance(config, dict) or config.get("schema") != SCHEMA
            or not required <= set(config) or set(config) - required - optional):
        _fail("mirror-pr-config-invalid", f"Expected {SCHEMA} with required fields")
    if not isinstance(config["github_host"], str) \
            or not _HOST.fullmatch(config["github_host"]):
        _fail("mirror-pr-config-invalid", "github_host is invalid")
    if not isinstance(config["github_repo"], str) \
            or not _REPO.fullmatch(config["github_repo"]):
        _fail("mirror-pr-config-invalid", "github_repo is invalid")
    if not isinstance(config["gitlab_remote"], str):
        _fail("mirror-pr-config-invalid", "gitlab_remote must be a URL")
    match = _REMOTE.fullmatch(config["gitlab_remote"])
    if match is None or any(part in ("", ".", "..") for part in match[2].split("/")):
        _fail("mirror-pr-config-invalid", "gitlab_remote is not an https project URL")
    if not isinstance(config["bridge_target"], str) or not config["bridge_target"].strip():
        _fail("mirror-pr-config-invalid", "bridge_target must be a non-empty string")
    base_branch = config.get("base_branch", "master")
    if not isinstance(base_branch, str) or not _BRANCH.fullmatch(base_branch) \
            or ".." in base_branch:
        _fail("mirror-pr-config-invalid", "base_branch is invalid")
    for key in ("mapping_file", "repo", "bridge_config"):
        config[key] = _absolute(config[key], key)
    if not Path(config["repo"]).is_dir():
        _fail("mirror-pr-repo-missing", "repo is not an existing directory")
    if not Path(config["mapping_file"]).is_file():
        _fail("mirror-pr-mapping-missing", "mapping_file does not exist")
    if not Path(config["bridge_config"]).is_file():
        _fail("mirror-pr-bridge-config-missing", "bridge_config does not exist")
    if "gitlab_state_dir" in config:
        config["gitlab_state_dir"] = _absolute(config["gitlab_state_dir"], "gitlab_state_dir")
    gitlab_host = match[1].lower()
    gitlab_project = match[2].removesuffix(".git")
    if "gitlab_mr_url" in config:
        if not isinstance(config["gitlab_mr_url"], str) or not config["gitlab_mr_url"].strip():
            _fail("mirror-pr-config-invalid", "gitlab_mr_url must be a non-empty string")
        try:
            ident = parse_gitlab_url(config["gitlab_mr_url"])
        except TGitError as error:
            _fail("mirror-pr-config-invalid", "gitlab_mr_url is not a canonical GitLab MR URL",
                  reason=error.code)
        if (ident["host"] != gitlab_host
                or ident["project"].lower() != gitlab_project.lower()):
            _fail("mirror-pr-config-invalid",
                  "gitlab_mr_url does not belong to the configured GitLab host/project",
                  expected_host=gitlab_host, observed_host=ident["host"],
                  expected_project=gitlab_project, observed_project=ident["project"])
        config["gitlab_mr_url"] = ident["url"]
    if "first_import" in config:
        first_import = config["first_import"]
        if not isinstance(first_import, dict) \
                or set(first_import) - {*FIRST_IMPORT_PINS, "provenance"}:
            _fail("mirror-pr-config-invalid",
                  "first_import must contain only trust pins and an optional provenance")
        if "provenance" in first_import and first_import["provenance"] not in (
                "live", "fixture"):
            _fail("mirror-pr-config-invalid",
                  "first_import.provenance must be live or fixture")
        for pin in FIRST_IMPORT_PINS:
            if pin in first_import:
                value = first_import[pin]
                if not isinstance(value, str) or not _DIGEST.fullmatch(value):
                    _fail("mirror-pr-config-invalid",
                          "first_import trust pins must be 64-hex digests", field=pin)
                first_import[pin] = value.lower()
    if "github_remote" in config and (
            not isinstance(config["github_remote"], str)
            or not _REMOTE_NAME.fullmatch(config["github_remote"])):
        _fail("mirror-pr-config-invalid", "github_remote is invalid")
    # Local mapping proof (file reads only; no network).
    from .compare import validate_pair
    from .pair_rewrite import owned_delivery

    gitlab_url = f"https://{gitlab_host}/{gitlab_project}/-/merge_requests/1"
    mapping_sha = sha256_file(config["mapping_file"])
    validate_pair(config["mapping_file"], gitlab_url, pr_url)
    route = resolve_route(config)
    try:
        owned_delivery(config, route, Path(config["repo"]).resolve())
    except PairError as error:
        _fail("mirror-pr-delivery-invalid",
              "delivery must declare owned absolute paths and a shared Dell route",
              reason=error.code)
    bridge_sha = sha256_file(config["bridge_config"])
    route_sha = digest(route["bridge_route"])
    binding = {"config_sha256": raw, "mapping_sha256": mapping_sha,
               "bridge_config_sha256": bridge_sha,
               "route_sha256": route_sha,
               "github_pr": pr_url, "gitlab_host": gitlab_host,
               "gitlab_project": gitlab_project,
               "gitlab_remote": config["gitlab_remote"], "repo": config["repo"],
               "base_branch": base_branch}
    return {**config, "base_branch": base_branch, "github_pr_url": pr_url,
            "_gitlab_host": gitlab_host,
            "_gitlab_project": gitlab_project}, binding


def build_adapter(config_path: Any, pr_value: Any, runner: Any) -> Any:
    """Validate all inputs locally, then construct the production adapter."""

    cfg_path = _absolute(config_path, "--config")
    try:
        raw = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as error:
        _fail("mirror-pr-config-invalid", "mirror-pr config is not readable JSON",
              reason=type(error).__name__)
    if not isinstance(raw, dict) or not isinstance(raw.get("github_host"), str) \
            or not isinstance(raw.get("github_repo"), str):
        _fail("mirror-pr-config-invalid", "Config lacks github host/repository")
    pr_url = resolve_pr_url(pr_value, raw["github_host"], raw["github_repo"])
    config, binding = load_config(cfg_path, pr_url)
    from .mirror_pr_adapter import MirrorPrAdapter
    return MirrorPrAdapter(cfg_path, config, binding, runner)


__all__ = ["SCHEMA", "build_adapter", "load_config", "resolve_pr_url",
           "resolve_route", "sha256_file"]
