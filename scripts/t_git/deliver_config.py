"""Delivery config validation and explicit revision selection."""

from __future__ import annotations

import json
import re
from pathlib import Path, PureWindowsPath
from typing import Any, Sequence

from . import CONFIG_SCHEMA_VERSION
from .errors import EXIT_INVALID, TGitError
from .proc import Runner

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")
RANGE_RE = re.compile(r"^([0-9a-f]{40})\.\.([0-9a-f]{40})$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
INTENTS = ("base", "transfer", "branch")


def _absolute(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        if Path(value).is_absolute():
            return True
    except (OSError, ValueError):
        pass
    try:
        return PureWindowsPath(value).is_absolute()
    except (TypeError, ValueError):
        return False


def _require(config: dict[str, Any], keys: Sequence[str]) -> None:
    missing = [key for key in keys if not config.get(key)]
    if missing:
        raise TGitError("config-incomplete",
                        "deliver config is missing: " + ", ".join(missing),
                        exit_code=EXIT_INVALID)


def load_config(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as error:
        raise TGitError("config-unreadable", f"deliver config is unreadable: {error}")
    if not isinstance(data, dict) or data.get("schema") != CONFIG_SCHEMA_VERSION:
        raise TGitError("config-malformed", f"expected schema {CONFIG_SCHEMA_VERSION}")
    return data


def _safe_branch(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text or not BRANCH_RE.fullmatch(text) or ".." in text \
            or text.startswith(("-", "/")) or text.endswith("/"):
        raise TGitError("selection-invalid", f"{label} is not a safe branch name")
    return text


def _sha(value: Any, label: str) -> str:
    text = str(value or "").strip().lower()
    if not SHA_RE.fullmatch(text):
        raise TGitError("selection-invalid", f"{label} must be a 40-hex SHA")
    return text


def _git(runner: Runner, worktree: Path, args: Sequence[str]) -> str:
    code, out, err = runner(["git", "-C", str(worktree), *args])
    if code != 0:
        raise TGitError("git-refused", f"git {' '.join(args)} failed",
                        exit_code=1, details={"detail": (err or out).strip()[:300]})
    return out.strip()


def resolve_selection(config: dict[str, Any], runner: Runner) -> dict[str, str]:
    """Resolve the caller's explicit commit/range/branch into one tip and base."""
    worktree = Path(str(config["worktree"]))
    if not worktree.is_dir():
        raise TGitError("worktree-missing", f"worktree does not exist: {worktree}")
    selection = config.get("selection") or {}
    if not isinstance(selection, dict):
        raise TGitError("selection-invalid", "selection must be an object")
    chosen = [key for key in ("commit", "range", "branch") if selection.get(key)]
    if len(chosen) != 1:
        raise TGitError("selection-invalid",
                        "select exactly one of selection.commit, selection.range, "
                        "selection.branch")
    branch = _safe_branch(config.get("branch"), "branch")
    mode = chosen[0]
    base = str(config.get("base") or "").strip().lower()
    if mode == "range":
        match = RANGE_RE.match(str(selection["range"]).strip().lower())
        if match is None:
            raise TGitError("selection-invalid", "selection.range must be <sha>..<sha>")
        range_base, commit = match.group(1), match.group(2)
        if base and base != range_base:
            raise TGitError("selection-invalid",
                            "selection.range base differs from the configured base")
        base = range_base
        _git(runner, worktree, ["cat-file", "-e", f"{commit}^{{commit}}"])
    elif mode == "commit":
        commit = _sha(selection["commit"], "selection.commit")
        _git(runner, worktree, ["cat-file", "-e", f"{commit}^{{commit}}"])
    else:
        branch = _safe_branch(selection["branch"], "selection.branch")
        commit = _git(runner, worktree, ["rev-parse", f"{branch}^{{commit}}"]).lower()
    commit = _sha(commit, "selected commit")
    configured = str(config.get("commit") or "").strip().lower()
    if configured and configured != commit:
        raise TGitError("selection-invalid", "configured commit differs from the selection")
    if not base:
        raise TGitError("selection-invalid", "base is required to pin the delivery target")
    _git(runner, worktree, ["merge-base", "--is-ancestor", base, commit])
    if config.get("history") == "rewritten":
        head_branch = _git(runner, worktree, ["rev-parse", "--abbrev-ref", "HEAD"])
        if head_branch != "HEAD":
            raise TGitError("branch-mismatch",
                            f"worktree HEAD is {head_branch!r}, not the detached prepared artifact",
                            hint="Use the verified artifact worktree that holds the rewritten commits.")
    else:
        head_branch = _git(runner, worktree, ["symbolic-ref", "--short", "HEAD"])
        if head_branch != branch:
            raise TGitError("branch-mismatch",
                            f"worktree HEAD is {head_branch!r}, not {branch!r}",
                            hint="Check out the selected branch in the task worktree first.")
    return {"mode": mode, "base": base, "commit": commit, "branch": branch}


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    intent = str(config.get("intent") or "")
    if intent not in INTENTS:
        raise TGitError("intent-invalid", f"intent must be one of {', '.join(INTENTS)}")
    if not _absolute(config.get("receipt_dir")):
        raise TGitError("config-invalid", "receipt_dir must be absolute")
    job_id = str(config.get("job_id") or "").strip().lower()
    if job_id and not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise TGitError("config-invalid", "job_id must be 32 lowercase hex")
    if job_id:
        config["job_id"] = job_id
        if not str(config.get("token") or "").strip():
            raise TGitError(
                "config-invalid",
                "resuming a job_id needs the original token",
                hint="Keep the token from the run that submitted the job; never resubmit it.")
    # The normal Lenovo target is the installed task-runner checkout; its owned
    # drivers live in scripts/dell_lan, not directly in scripts/.
    if not config.get("lenovo_driver_dir") and _absolute(config.get("lenovo_skill_dir")):
        config["lenovo_driver_dir"] = str(
            PureWindowsPath(str(config["lenovo_skill_dir"])) / "scripts" / "dell_lan")
    authorize = config.get("authorize") or []
    if isinstance(authorize, str):
        authorize = [item.strip() for item in authorize.split(",") if item.strip()]
    if not isinstance(authorize, list) or not all(isinstance(item, str) for item in authorize):
        raise TGitError("config-invalid", "authorize must be a string list")
    if "create_only" in config:
        create_only = config["create_only"]
        if not isinstance(create_only, bool):
            raise TGitError("config-invalid", "create_only must be boolean")
        if create_only:
            if intent != "branch":
                raise TGitError("config-invalid", "create_only requires branch intent")
            if (config.get("history") or "fast-forward") != "fast-forward":
                raise TGitError("config-invalid",
                                "create_only requires fast-forward history")
            if "publish-rewrite" in authorize or config.get("rewrite"):
                raise TGitError("config-invalid",
                                "create_only conflicts with rewrite proof")
            if config.get("expected_remote_sha") or config.get("expected_previous"):
                raise TGitError("config-invalid",
                                "create_only conflicts with expected leases")
    if intent == "base":
        prep = config.get("base_prepare") or {}
        if not isinstance(prep, dict):
            raise TGitError("config-invalid", "base_prepare must be an object")
        _require(config, ["shared", "queue", "key_file", "lenovo_skill_dir",
                          "lenovo_python"])
        _require(prep, ["repo", "repo_out", "ref_full", "lenovo_checkout"])
        for name in ("repo", "repo_out", "lenovo_checkout"):
            if not _absolute(prep.get(name)):
                raise TGitError("config-invalid", f"base_prepare.{name} must be absolute")
        for name in ("shared", "queue", "key_file", "lenovo_skill_dir", "lenovo_python"):
            if not _absolute(config.get(name)):
                raise TGitError("config-invalid", f"{name} must be absolute")
        if not str(prep.get("ref_full") or "").startswith("refs/heads/"):
            raise TGitError("config-invalid", "base_prepare.ref_full must be refs/heads/<branch>")
        # The proven base ref names the branch exactly (nested names like
        # team/main included). A target branch that names a different branch
        # is contradictory input and is refused here, before any ref is
        # written or any job is submitted.
        branch = str(prep["ref_full"])[len("refs/heads/"):]
        _safe_branch(branch, "base_prepare.ref_full branch")
        for label, value in (("target_branch", config.get("target_branch")),
                             ("base_prepare.target_branch", prep.get("target_branch"))):
            if value and str(value) != branch:
                raise TGitError(
                    "config-invalid",
                    f"{label} {str(value)!r} does not match the proven base ref "
                    f"{str(prep['ref_full'])!r}",
                    hint="Set target_branch to the branch the base ref "
                         "advertises, or request that exact base ref.")
        if prep.get("target_branch"):
            _safe_branch(prep["target_branch"], "base_prepare.target_branch")
        if prep.get("task_worktree"):
            if not _absolute(prep["task_worktree"]):
                raise TGitError("config-invalid",
                                "base_prepare.task_worktree must be absolute")
            _safe_branch(prep.get("task_branch"), "base_prepare.task_branch")
    else:
        _require(config, ["worktree", "branch", "target_branch", "host", "project",
                          "shared", "queue", "key_file", "lenovo_checkout",
                          "lenovo_worktree", "lenovo_skill_dir", "lenovo_python"])
        for name in ("worktree", "shared", "queue", "key_file", "lenovo_checkout",
                     "lenovo_worktree", "lenovo_skill_dir", "lenovo_python"):
            if not _absolute(config.get(name)):
                raise TGitError("config-invalid", f"{name} must be absolute")
        if intent == "branch" and "push" not in authorize:
            raise TGitError("mutation-not-authorized",
                            "branch intent requires 'push' in authorize",
                            hint="Add \"push\" only when the user authorized publication.")
        history = config.get("history") or "fast-forward"
        if history not in ("fast-forward", "rewritten"):
            raise TGitError("config-invalid", "history must be fast-forward or rewritten")
        if history == "rewritten":
            if intent != "branch" or "publish-rewrite" not in authorize:
                raise TGitError("mutation-not-authorized",
                                "rewritten history requires branch intent and "
                                "'publish-rewrite' in authorize")
            rewrite = config.get("rewrite")
            keys = {"artifact_sha256", "plan_sha256", "expected_old_sha",
                    "expected_base_sha", "tree_sha"}
            if (not isinstance(rewrite, dict) or set(rewrite) != keys
                    or any(not isinstance(rewrite[key], str) for key in keys)):
                raise TGitError("config-invalid",
                                "rewritten history requires exact artifact and lease proof")
            for name, size in (("artifact_sha256", 64), ("plan_sha256", 64),
                               ("expected_old_sha", 40), ("expected_base_sha", 40),
                               ("tree_sha", 40)):
                value = rewrite[name]
                if len(value) != size or any(char not in "0123456789abcdef" for char in value):
                    raise TGitError("config-invalid", f"rewrite.{name} has the wrong shape")
            if (str(config.get("base") or "").lower() != rewrite["expected_base_sha"]
                    or str(config.get("expected_remote_sha") or "").lower()
                    != rewrite["expected_old_sha"]
                    or str(config.get("expected_previous") or "").lower()
                    != rewrite["expected_old_sha"]):
                raise TGitError("config-invalid",
                                "rewrite proof must match the configured base and old head")
        elif "publish-rewrite" in authorize:
            raise TGitError("config-invalid",
                            "publish-rewrite authorization needs history=rewritten")
        if intent == "transfer":
            if "push" in authorize:
                raise TGitError("mutation-not-authorized",
                                "transfer intent must not authorize push")
            if "import" not in authorize:
                raise TGitError("mutation-not-authorized",
                                "transfer intent requires 'import' in authorize",
                                hint="Add \"import\" only when the user authorized the branch import.")
            _require(config, ["anchor_repo"])
            if not _absolute(config.get("anchor_repo")):
                raise TGitError("config-invalid", "anchor_repo must be absolute")
            anchor = Path(str(config["anchor_repo"]))
            worktree = Path(str(config["worktree"]))
            if str(anchor).lower() == str(worktree).lower():
                raise TGitError(
                    "config-invalid",
                    "anchor_repo must be a separate checkout at the base SHA",
                    hint="Pass the read-only anchored copy; the task worktree holds the tip.")
            if not anchor.is_dir():
                raise TGitError("config-invalid",
                                f"anchor_repo does not exist: {anchor}")
    if str(config.get("dialect") or "") not in ("cmd", "powershell"):
        raise TGitError("config-invalid", "dialect must be cmd or powershell")
    return {**config, "intent": intent, "authorize": authorize}
