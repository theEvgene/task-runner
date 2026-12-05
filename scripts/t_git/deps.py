"""Thin consumer of the owned npm cache restore and worktree provisioning.

The signed Lenovo-to-Dell transfer, classification, and disposable offline
proof stay in `scripts/dell_lan/dell_deps_restore.py` (including the
`--lenovo-npm-cache` route). This module validates the explicit inputs,
builds that driver's argv, and optionally attaches the restored cache to a
worktree through `scripts/dell_env/setup-worktree-deps.ps1`. Credentials are
never copied: the worktree `.npmrc` is not used by the offline path.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Any

from . import DEPS_SCHEMA_VERSION
from .errors import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitError, next_action
from .proc import Runner, last_json_object, run_json

DEPS_CONFIG_SCHEMA = "t-git-deps-config/1"
RESTORE_RECEIPT_SCHEMA = "dell-deps-restore/1"
TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")
SCRIPTS = Path(__file__).resolve().parents[1]
DELL = SCRIPTS / "dell_lan"
SETUP = SCRIPTS / "dell_env" / "setup-worktree-deps.ps1"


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


def load_config(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as error:
        raise TGitError("config-unreadable", f"deps config is unreadable: {error}")
    if not isinstance(data, dict) or data.get("schema") != DEPS_CONFIG_SCHEMA:
        raise TGitError("config-malformed", f"expected schema {DEPS_CONFIG_SCHEMA}")
    return data


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    for name in ("worktree", "cache_dir", "scratch_root", "receipt"):
        if not _absolute(config.get(name)):
            raise TGitError("config-invalid", f"{name} must be absolute")
    worktree = Path(str(config["worktree"]))
    lockfile = str(config.get("lockfile") or "package-lock.json")
    if lockfile not in ("package-lock.json", "npm-shrinkwrap.json"):
        raise TGitError("config-invalid",
                        f"lockfile {lockfile!r} is not an npm-supported lock "
                        "name (package-lock.json or npm-shrinkwrap.json)")
    if not (worktree / lockfile).is_file():
        raise TGitError("lockfile-missing", f"worktree has no {lockfile}")
    # npm selects npm-shrinkwrap.json over package-lock.json when both exist,
    # so a package-lock.json proof would not be the lock npm actually applies.
    if lockfile == "package-lock.json" \
            and (worktree / "npm-shrinkwrap.json").is_file():
        raise TGitError(
            "lockfile-precedence-conflict",
            "the worktree contains npm-shrinkwrap.json: npm ci would select it "
            "over package-lock.json, so package-lock.json cannot be the "
            "verified effective lock",
            exit_code=EXIT_INVALID,
            hint='Set "lockfile": "npm-shrinkwrap.json" to prove the lock npm '
                 "actually selects, or remove the shrinkwrap.")
    if config.get("skip_tests") and not str(config.get("skip_tests_reason") or "").strip():
        raise TGitError("config-invalid", "skip_tests needs skip_tests_reason")
    if config.get("ignore_scripts") and not str(config.get("ignore_scripts_reason") or "").strip():
        raise TGitError("config-invalid", "ignore_scripts needs ignore_scripts_reason")
    lenovo = config.get("lenovo") or {}
    if not isinstance(lenovo, dict):
        raise TGitError("config-invalid", "lenovo must be an object")
    cache = lenovo.get("npm_cache")
    source = lenovo.get("source_dir")
    if bool(cache) == bool(source):
        raise TGitError("config-invalid",
                        "set exactly one of lenovo.npm_cache or lenovo.source_dir")
    for label, value in (("lenovo.npm_cache", cache), ("lenovo.source_dir", source)):
        if value and not _absolute(value):
            raise TGitError("config-invalid", f"{label} must be absolute on Lenovo")
    for name in ("shared", "queue", "key_file", "python", "driver_dir"):
        if not _absolute(lenovo.get(name)):
            raise TGitError("config-invalid", f"lenovo.{name} must be absolute")
    if lenovo.get("shared_lenovo") and not _absolute(lenovo["shared_lenovo"]):
        raise TGitError("config-invalid", "lenovo.shared_lenovo must be absolute")
    token = str(lenovo.get("token") or "")
    if token and not TOKEN_RE.fullmatch(token):
        raise TGitError("config-invalid", "lenovo.token must be 16 lowercase hex")
    attach = config.get("attach") or {}
    if attach and not isinstance(attach, dict):
        raise TGitError("config-invalid", "attach must be an object")
    if attach.get("cache_root") and not _absolute(attach["cache_root"]):
        raise TGitError("config-invalid", "attach.cache_root must be absolute")
    return config


def build_restore_argv(config: dict[str, Any]) -> list[str]:
    lenovo = config["lenovo"]
    argv = [sys.executable, str(DELL / "dell_deps_restore.py"),
            "--project", str(config["worktree"]),
            "--lockfile", str(config.get("lockfile") or "package-lock.json"),
            "--cache-dir", str(config["cache_dir"]),
            "--scratch-root", str(config["scratch_root"]),
            "--receipt", str(config["receipt"]),
            "--public-registry", str(config.get("public_registry") or
                                     "https://registry.npmjs.org"),
            "--queue", str(lenovo["queue"]), "--key-file", str(lenovo["key_file"]),
            "--shared", str(lenovo["shared"]),
            "--lenovo-python", str(lenovo["python"]),
            "--lenovo-driver-dir", str(lenovo["driver_dir"]),
            "--lenovo-shared", str(lenovo.get("shared_lenovo") or lenovo["shared"])]
    if lenovo.get("npm_cache"):
        argv += ["--lenovo-npm-cache", str(lenovo["npm_cache"])]
    else:
        argv += ["--lenovo-source-dir", str(lenovo["source_dir"])]
    if lenovo.get("token"):
        argv += ["--token", str(lenovo["token"])]
    if config.get("skip_tests"):
        argv += ["--skip-tests", "--skip-tests-reason", str(config["skip_tests_reason"])]
    if config.get("ignore_scripts"):
        argv += ["--ignore-scripts", "--ignore-scripts-reason",
                 str(config["ignore_scripts_reason"])]
    return argv


def _provision_receipt(config: dict[str, Any]) -> Path:
    receipt = Path(str(config["receipt"]))
    suffix = receipt.suffix or ".json"
    return receipt.with_name(f"{receipt.stem}.provision{suffix}")


def build_provision_argv(config: dict[str, Any], *, verify_only: bool) -> list[str]:
    argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(SETUP), "-WorktreePath", str(config["worktree"]),
            # The provisioner must prove the lock the config selected — the
            # same content npm would apply — never a hardcoded default.
            "-LockfileName", str(config.get("lockfile") or "package-lock.json"),
            "-NpmCacheDir", str(config["cache_dir"]),
            "-Receipt", str(_provision_receipt(config))]
    if verify_only:
        argv.append("-VerifyOnly")
    else:
        attach = config.get("attach") or {}
        argv += ["-CacheRoot", str(attach["cache_root"])]
        argv.append("-OfflineOnly")
    return argv


def _same_path(left: Any, right: Any) -> bool:
    try:
        return os.path.normcase(os.path.abspath(str(left))) == \
            os.path.normcase(os.path.abspath(str(right)))
    except (OSError, ValueError):
        return False


def _bound_receipt(path: Path, *, started: float, result: dict[str, Any],
                   project: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read the driver receipt only when this invocation wrote it.

    The driver prints only schema/verdict on stdout and keeps the offline
    install proof in the receipt. A stale or foreign receipt must not be
    accepted as this run's evidence.
    """

    try:
        stat = path.stat()
    except OSError:
        return None, "receipt-missing"
    if stat.st_mtime < started - 2.0:
        return None, "receipt-stale"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None, "receipt-unreadable"
    if not isinstance(data, dict) or data.get("schema") != RESTORE_RECEIPT_SCHEMA:
        return None, "receipt-schema-mismatch"
    if data.get("verdict") != result.get("verdict"):
        return None, "receipt-verdict-mismatch"
    if data.get("project") and not _same_path(data.get("project"), project):
        return None, "receipt-project-mismatch"
    return data, None


def restore(config_path: str | Path, *, runner: Runner, plan: bool = False,
            verify_only: bool = False) -> tuple[dict[str, Any], int]:
    config = validate_config(load_config(config_path))
    restore_argv = build_restore_argv(config)
    provision_argv = (build_provision_argv(config, verify_only=verify_only)
                      if verify_only or config.get("attach") else None)
    if plan:
        steps = ([{"stage": "offline-verify", "argv": provision_argv}]
                 if verify_only else [{"stage": "deps-restore", "argv": restore_argv}])
        if provision_argv is not None and not verify_only:
            steps.append({"stage": "offline-attach", "argv": provision_argv})
        payload = {"schema": DEPS_SCHEMA_VERSION, "ok": True, "command": "deps-restore",
                   "planned": True, "verifyOnly": verify_only, "steps": steps,
                   "next_actions": []}
        return payload, EXIT_OK
    proof = None
    if verify_only:
        code, out, err = runner(provision_argv)
        receipt = last_json_object(out)
        if receipt is None:
            raise TGitError("verify-no-result",
                            f"offline verification returned no JSON (exit {code})",
                            exit_code=EXIT_UNKNOWN,
                            details={"detail": (err or out).strip()[:300]})
        proof = receipt
        ok = code == 0 and str(receipt.get("verdict") or "") == "verified"
        payload = {"schema": DEPS_SCHEMA_VERSION, "ok": ok, "command": "deps-restore",
                   "verifyOnly": True, "verification": receipt,
                   "next_actions": [] if ok else [next_action(
                       "restore", "t-git deps-restore --config <config>",
                       "Run the owned-cache restore before verifying offline")]}
        return payload, EXIT_OK if ok else EXIT_UNKNOWN
    started = time.time()
    result = run_json(runner, restore_argv, what="deps restore")
    verdict = str(result.get("verdict") or "")
    ok = verdict in ("ready", "ready-tests-skipped")
    receipt, receipt_problem = _bound_receipt(
        Path(str(config["receipt"])), started=started, result=result,
        project=Path(str(config["worktree"])))
    if receipt is None:
        raise TGitError(
            "deps-receipt-unbound",
            f"deps restore receipt is not bound to this run: {receipt_problem}",
            exit_code=EXIT_UNKNOWN,
            hint="Inspect the receipt path and rerun; never accept a stale receipt.",
            details={"receipt": str(config["receipt"]),
                     "problem": receipt_problem, "stdoutVerdict": verdict})
    tests = receipt.get("tests") if isinstance(receipt.get("tests"), dict) else {}
    npm_argv = [str(item) for item in receipt.get("npmArgv") or []]
    offline_proof = bool(
        ok
        and receipt.get("lockUnchanged") is True
        and receipt.get("projectUntouched") is True
        and "--offline" in npm_argv)
    provisioned = None
    if ok and config.get("attach") and config["attach"].get("cache_root"):
        code, out, err = runner(provision_argv)
        provisioned = last_json_object(out)
        if provisioned is None or code != 0 or provisioned.get("verdict") != "attached":
            raise TGitError("deps-attach-failed",
                            "restored cache could not be attached offline",
                            exit_code=EXIT_UNKNOWN,
                            details={"exit": code,
                                     "detail": (err or out).strip()[:300]})
    payload = {"schema": DEPS_SCHEMA_VERSION, "ok": ok, "command": "deps-restore",
               "verdict": verdict, "receipt": str(config["receipt"]),
               "restore": result, "receiptEvidence": receipt,
               "verification": proof,
               "provisioned": provisioned,
               "offlineProof": offline_proof,
               "testsVerdict": {"ran": bool(tests.get("ran")),
                                "exitCode": tests.get("exitCode")},
               "next_actions": [] if ok else [next_action(
                   "inspect", f"Get-Content -LiteralPath '{config['receipt']}'",
                   "Inspect the recorded refusal before retrying")]}
    return payload, EXIT_OK if ok else (EXIT_UNKNOWN if verdict == "unknown" else 1)
