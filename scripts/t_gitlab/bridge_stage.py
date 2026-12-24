"""Bridge configuration, payload staging, and receipt parsing helpers."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .models import (
    EXIT_INVALID,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    redact_secrets,
)

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
LAN_BRIDGE_DIR = SCRIPTS_DIR / "lan_bridge"
DELL_LAN_DIR = SCRIPTS_DIR / "dell_lan"

for _dep in (LAN_BRIDGE_DIR, DELL_LAN_DIR):
    if str(_dep) not in sys.path:
        sys.path.insert(0, str(_dep))

import lan_bridge as bridge  # noqa: E402
import wait as bridge_wait  # noqa: E402

CONFIG_SCHEMA = "task-runner/lan-bridge-config/1"
MUTATING_COMMANDS = frozenset(
    {
        "reply",
        "resolve",
        "comment-line",
        "transfer-review",
        "create-mr",
        "set-draft",
        "update-mr",
        "close-mr",
        "append-image",
        "approve",
        "job-retry",
        "rebase",
        "merge-mr",
    }
)


def default_config_path() -> Path:
    return Path.home() / ".config" / "task-runner" / "lan-bridge.json"


def _load_key_checked(cfg: dict[str, Any]) -> bytes:
    if cfg.get("bridge_route") is not None:
        from t_lan.config import load_target_key
        from t_lan.models import TLanError
        from .bridge_target import check_route
        check_route(cfg, cfg["bridge_route"])
        try:
            return load_target_key({**cfg, "target": cfg["bridge_target"]})
        except TLanError as exc:
            raise TGitlabError("bridge_key_error", "Cannot load the named route's signed bridge key.",
                              exit_code=EXIT_INVALID) from exc
    try:
        return bridge.load_key(str(cfg["key_file"]), str(cfg["key_format"]), str(cfg["queue_dir"]))
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, OSError, ValueError) as exc:
        raise TGitlabError(
            "bridge_key_error",
            f"Cannot load signed bridge HMAC key: {exc}",
            exit_code=EXIT_INVALID,
            hint="Verify --key-file and --key-format outside the queue and repository",
        ) from exc


def _cleanup_staged_files(paths: list[str] | list[Path] | None) -> None:
    for entry in paths or []:
        try:
            p = Path(str(entry))
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def load_bridge_config(
    *,
    config_path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load non-secret LAN bridge settings from lan-bridge.json plus CLI overrides."""
    ov = {k: v for k, v in (overrides or {}).items() if v is not None}
    all_required_supplied = all(
        str(ov.get(k) or "").strip() for k in ("queue", "key_file", "lenovo_python", "lenovo_checkout")
    )
    path = Path(config_path) if config_path else default_config_path()
    loaded: dict[str, Any] = {}
    if config_path or (not all_required_supplied and path.is_file()):
        if not path.is_file():
            raise TGitlabError(
                "bridge_config_missing",
                f"Config file not found: {path}",
                exit_code=EXIT_INVALID,
                hint="Configure lan-bridge.json per docs/lan-bridge-config.md, pass --queue/--key-file/--lenovo-python/--lenovo-checkout, or pass --mode lenovo-local on Lenovo",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TGitlabError("bridge_config_invalid", f"Cannot read {path}: {exc}", exit_code=EXIT_INVALID) from exc
        if not isinstance(raw, dict):
            raise TGitlabError("bridge_config_invalid", f"Expected JSON object in {path}", exit_code=EXIT_INVALID)
        if raw.get("schema") and raw.get("schema") != CONFIG_SCHEMA:
            raise TGitlabError("bridge_config_invalid", f"Unexpected schema in {path}", exit_code=EXIT_INVALID)
        loaded = raw

    wait_raw = ov.get("wait") if "wait" in ov else loaded.get("wait_seconds", 600.0)
    poll_raw = ov.get("poll") if "poll" in ov else loaded.get("poll_seconds", 30.0)
    job_to_raw = ov.get("job_timeout") if "job_timeout" in ov else loaded.get("job_timeout_seconds", 300)
    try:
        wait_val = float(wait_raw)
        poll_val = float(poll_raw)
    except (TypeError, ValueError) as exc:
        raise TGitlabError("invalid_bridge_timing", f"Invalid --wait/--poll timing: {exc}", exit_code=EXIT_INVALID) from exc
    if not math.isfinite(wait_val) or wait_val <= 0 or not math.isfinite(poll_val) or poll_val <= 0:
        raise TGitlabError("invalid_bridge_timing", "--wait and --poll must be positive finite numbers", exit_code=EXIT_INVALID)
    if isinstance(job_to_raw, bool):
        raise TGitlabError("invalid_bridge_timeout", "--job-timeout must be an integer 1..600", exit_code=EXIT_INVALID)
    try:
        job_to_val = int(job_to_raw)
    except (TypeError, ValueError) as exc:
        raise TGitlabError("invalid_bridge_timeout", f"Invalid --job-timeout: {exc}", exit_code=EXIT_INVALID) from exc
    if job_to_val < 1 or job_to_val > 600:
        raise TGitlabError("invalid_bridge_timeout", "--job-timeout must stay between 1 and 600 seconds", exit_code=EXIT_INVALID)

    cfg = {
        "queue_dir": ov.get("queue") or loaded.get("queue_dir") or os.environ.get("T_GITLAB_QUEUE"),
        "key_file": ov.get("key_file") or loaded.get("key_file") or os.environ.get("T_GITLAB_KEY_FILE"),
        "key_format": ov.get("key_format") or loaded.get("key_format") or "raw",
        "lenovo_python": ov.get("lenovo_python") or loaded.get("lenovo_python") or os.environ.get("T_GITLAB_LENOVO_PYTHON"),
        "lenovo_checkout": ov.get("lenovo_checkout") or loaded.get("lenovo_checkout") or os.environ.get("T_GITLAB_LENOVO_CHECKOUT"),
        "shared_dell_dir": ov.get("shared_dell_dir") or loaded.get("shared_dell_dir") or os.environ.get("T_GITLAB_SHARED_DELL_DIR"),
        "shared_lenovo_dir": ov.get("shared_lenovo_dir") or loaded.get("shared_lenovo_dir") or os.environ.get("T_GITLAB_SHARED_LENOVO_DIR"),
        "wait": wait_val,
        "poll": poll_val,
        "job_timeout": job_to_val,
        "max_output": int(ov.get("max_output") if "max_output" in ov else 262144),
    }
    missing = [
        name
        for name in ("queue_dir", "key_file", "lenovo_python", "lenovo_checkout")
        if not str(cfg.get(name) or "").strip()
    ]
    if missing:
        raise TGitlabError(
            "bridge_config_missing",
            f"Missing signed bridge configuration: {', '.join(missing)}",
            exit_code=EXIT_INVALID,
            hint="Configure %USERPROFILE%\\.config\\task-runner\\lan-bridge.json per docs/lan-bridge-config.md, pass --queue/--key-file/--lenovo-python/--lenovo-checkout, or pass --mode lenovo-local on Lenovo",
        )
    return cfg


def _stage_text_file(
    *,
    content: str,
    prefix: str,
    cfg: dict[str, Any],
    op_id: str,
    stage_name: str | None = None,
) -> tuple[Path, str]:
    """Write UTF-8 text into shared LAN directory and return (dell_path, lenovo_path)."""
    dell_root = cfg.get("shared_dell_dir")
    lenovo_root = cfg.get("shared_lenovo_dir")
    if not dell_root or not lenovo_root:
        raise TGitlabError(
            "shared_dir_required",
            "Staging free-text or image payloads over signed bridge requires --shared-dell-dir and --shared-lenovo-dir",
            exit_code=EXIT_INVALID,
        )
    stage_name = stage_name or f"t-gitlab-{op_id}-{prefix}-{uuid.uuid4().hex[:8]}.txt"
    dell_dir = Path(str(dell_root)) / "t-gitlab-staging"
    dell_dir.mkdir(parents=True, exist_ok=True)
    dell_path = dell_dir / stage_name
    try:
        with dell_path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    except FileExistsError:
        if dell_path.read_bytes() != content.encode("utf-8"):
            raise TGitlabError("staging_conflict", "Staged content differs from request", exit_code=EXIT_INVALID)
    sep = "\\" if "\\" in str(lenovo_root) else "/"
    lenovo_base = str(lenovo_root).rstrip("/\\")
    lenovo_path = f"{lenovo_base}{sep}t-gitlab-staging{sep}{stage_name}"
    return dell_path, lenovo_path


def stage_binary_file(
    *,
    local_file: Path,
    cfg: dict[str, Any],
    op_id: str,
) -> tuple[Path, str]:
    """Copy a local image file onto the shared LAN folder and return (dell_path, lenovo_path)."""
    if not local_file.is_file() or local_file.stat().st_size == 0:
        raise TGitlabError("image_unreadable", f"Image file missing or empty: {local_file}", exit_code=EXIT_INVALID)
    dell_root = cfg.get("shared_dell_dir")
    lenovo_root = cfg.get("shared_lenovo_dir")
    if not dell_root or not lenovo_root:
        raise TGitlabError(
            "shared_dir_required",
            "Staging image files requires --shared-dell-dir and --shared-lenovo-dir",
            exit_code=EXIT_INVALID,
        )
    ext = local_file.suffix.lower() or ".bin"
    stage_name = f"t-gitlab-{op_id}-{local_file.stem[:24]}-{uuid.uuid4().hex[:6]}{ext}"
    dell_dir = Path(str(dell_root)) / "t-gitlab-staging"
    dell_dir.mkdir(parents=True, exist_ok=True)
    dell_path = dell_dir / stage_name
    shutil.copy2(local_file, dell_path)
    sep = "\\" if "\\" in str(lenovo_root) else "/"
    lenovo_base = str(lenovo_root).rstrip("/\\")
    lenovo_path = f"{lenovo_base}{sep}t-gitlab-staging{sep}{stage_name}"
    return dell_path, lenovo_path


def build_lenovo_argv(
    command: str,
    params: dict[str, Any],
    cfg: dict[str, Any],
    op_id: str,
    *,
    staged_out: list[Path] | None = None,
) -> tuple[list[str], str]:
    """Construct exact argv + PowerShell transport script path for Lenovo."""
    checkout = str(cfg["lenovo_checkout"]).rstrip("/\\")
    sep = "\\" if "\\" in checkout else "/"
    script_path = f"{checkout}{sep}scripts{sep}t-gitlab.py"
    argv: list[str] = [str(cfg["lenovo_python"]), "-X", "utf8", script_path, command]
    if command == "auto-merge":
        action = str(params.get("action") or "").strip()
        if action:
            argv.append(action)
    argv += ["--mode", "lenovo-local"]

    if cfg.get("shared_lenovo_dir"):
        lroot = str(cfg["shared_lenovo_dir"]).rstrip("/\\")
        lsep = "\\" if "\\" in lroot else "/"
        argv += ["--chunk-dir", f"{lroot}{lsep}t-gitlab-chunks"]

    def _add_opt(flag: str, key: str) -> None:
        val = params.get(key)
        if isinstance(val, list):
            for item in val:
                if item is not None and item != "":
                    argv.extend([flag, str(item)])
        elif val is not None and val != "":
            argv.extend([flag, str(val)])

    def _add_flag(flag: str, key: str) -> None:
        if params.get(key):
            argv.append(flag)

    for flag, key in (
        ("--url", "url"),
        ("--host", "host"),
        ("--project", "project"),
        ("--source-branch", "source_branch"),
        ("--target-branch", "target_branch"),
        ("--expected-sha", "expected_sha"),
        ("--pair-state-sha256", "pair_state_sha256"),
        ("--discussion-sha256", "discussion_sha256"),
        ("--expected-pipeline-id", "expected_pipeline_id"),
        ("--discussion-id", "discussion_id"),
        ("--note-id", "note_id"),
        ("--pr", "pr"),
        ("--repo", "repo"),
        ("--path", "path"),
        ("--new-line", "new_line"),
        ("--job-id", "job_id"),
        ("--max-mrs", "max_mrs"),
        ("--limit", "limit"),
        ("--handle", "handle"),
        ("--chunk", "chunk"),
        ("--op-id", "op_id"),
        ("--reconcile-b64", "reconcile_b64"),
        ("--reconcile-file", "reconcile_file"),
    ):
        _add_opt(flag, key)

    for flag, key in (
        ("--pair-state", "pair_state"),
        ("--require-approval", "require_approval"),
        ("--safe-to-retry", "safe_to_retry"),
        ("--unresolved", "unresolved"),
        ("--include-system", "include_system"),
        ("--include-non-resolvable", "include_non_resolvable"),
        ("--allow-resolved", "allow_resolved"),
        ("--resolved", "resolved"),
        ("--unresolve", "unresolve"),
        ("--draft", "draft"),
        ("--ready", "ready"),
        ("--remove-source-branch", "remove_source_branch"),
        ("--keep-source-branch", "keep_source_branch"),
        ("--plan", "plan"),
        ("--apply", "apply"),
        ("--attempt-summary", "attempt_summary"),
        ("--observe-only", "observe_only"),
        ("--resolve-discussions", "resolve_discussions"),
    ):
        _add_flag(flag, key)

    if command == "merge-mr":
        # Render the canonical boolean: validated params carry squash=False for
        # --no-squash, so the worker must receive --no-squash (not the default).
        no_squash = params.get("squash") is False or params.get("no_squash") is True
        argv.append("--no-squash" if no_squash else "--squash")

    alt_val = params.get("alt")
    if alt_val is not None and alt_val != "":
        alt_str = str(alt_val)
        needs_staging = bool(cfg.get("shared_dell_dir") and cfg.get("shared_lenovo_dir")) or any(
            ch in alt_str for ch in ('"', "\n", "\r", "$", "'")
        )
        if needs_staging:
            dell_txt, lenovo_txt = _stage_text_file(content=alt_str, prefix="alt", cfg=cfg, op_id=op_id)
            if staged_out is not None:
                staged_out.append(dell_txt)
            argv.extend(["--alt-file", lenovo_txt])
        else:
            argv.extend(["--alt", alt_str])

    for text_key, file_flag in (("body", "--body-file"), ("title", "--title-file"), ("description", "--description-file")):
        val = params.get(text_key)
        if val is not None and (val != "" or (text_key == "description" and params.get("explicit_empty_description"))):
            dell_txt, lenovo_txt = _stage_text_file(content=str(val), prefix=text_key, cfg=cfg, op_id=op_id)
            if staged_out is not None:
                staged_out.append(dell_txt)
            argv.extend([file_flag, lenovo_txt])

    if params.get("position") is not None:
        pos_json = json.dumps(params["position"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        dell_pos, lenovo_pos = _stage_text_file(content=pos_json, prefix="position", cfg=cfg, op_id=op_id)
        if staged_out is not None:
            staged_out.append(dell_pos)
        argv.extend(["--position-file", lenovo_pos])

    if command in ("pipeline-verify", "mr-summary", "merge-mr", "remediation-overview") and (command == "pipeline-verify" or params.get("profile_file")):
        source = Path(params["profile_file"])
        staged, remote = stage_binary_file(local_file=source, cfg=cfg, op_id=op_id)
        try:
            digest = hashlib.sha256(staged.read_bytes()).hexdigest()
            if digest != params["profile_sha256"]:
                raise TGitlabError("profile_digest_mismatch", "Profile changed during staging", exit_code=EXIT_INVALID)
        except (OSError, TGitlabError):
            _cleanup_staged_files([staged])
            raise
        if staged_out is not None:
            staged_out.append(staged)
        argv.extend(["--profile-file", remote, "--profile-sha256", digest])
        for key in ("max_polls", "interval_seconds"):
            if params.get(key) is not None:
                argv.extend(["--" + key.replace("_", "-"), str(params[key])])

    if command == "ci-wait":
        for key in ("max_polls", "interval_seconds"):
            if params.get(key) is not None:
                argv.extend(["--" + key.replace("_", "-"), str(params[key])])

    if params.get("image_file"):
        dell_img, lenovo_img = stage_binary_file(local_file=Path(str(params["image_file"])), cfg=cfg, op_id=op_id)
        if staged_out is not None:
            staged_out.append(dell_img)
        argv.extend(["--image-file", lenovo_img])

    if params.get("input_file"):
        from .transfer_review_evidence import stage_transfer_input_argv

        argv.extend(
            stage_transfer_input_argv(
                params,
                cfg=cfg,
                op_id=op_id,
                stage_binary_file=stage_binary_file,
                cleanup_staged_files=_cleanup_staged_files,
                staged_out=staged_out,
            )
        )

    return argv, script_path


def _parse_receipt_from_payload(payload: dict[str, Any], job_id: str, op_id: str, *, preserve_op_id: bool = False) -> tuple[dict[str, Any], int, dict[str, Any]]:
    """Extract authoritative t-gitlab JSON receipt from sealed bridge payload and classify via wait.py."""
    classification = bridge_wait.classify_result(payload)
    if payload.get("timed_out"):
        raise TGitlabError(
            "bridge_job_timed_out",
            f"Lenovo worker timed out executing job {job_id}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint=f"Run `t-gitlab resume --op-id {op_id}` to inspect readback without resubmitting",
            details={"job_id": job_id, "op_id": op_id, "classification": classification},
        )
    if payload.get("output_truncated"):
        raise TGitlabError(
            "bridge_output_truncated",
            f"Lenovo output truncated on job {job_id}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint=f"Inspect or resume op_id {op_id}; use chunked commands for large payloads",
            details={"job_id": job_id, "op_id": op_id, "classification": classification},
        )
    stdout_text = str(payload.get("stdout") or "").strip()
    if not stdout_text:
        stderr_text = redact_secrets(str(payload.get("stderr") or ""))[:300]
        raise TGitlabError(
            "bridge_empty_stdout",
            f"Lenovo job {job_id} produced empty stdout: {stderr_text}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            hint=f"Run `t-gitlab resume --op-id {op_id}` before retrying",
            details={"job_id": job_id, "op_id": op_id, "classification": classification},
        )
    try:
        receipt = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise TGitlabError(
            "bridge_invalid_receipt",
            f"Lenovo job {job_id} stdout is not valid JSON: {exc}",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"job_id": job_id, "op_id": op_id, "classification": classification},
        ) from exc
    if not isinstance(receipt, dict):
        raise TGitlabError(
            "bridge_invalid_receipt",
            "Receipt is not a JSON object",
            exit_code=EXIT_UNKNOWN_MUTATION,
            details={"job_id": job_id, "op_id": op_id, "classification": classification},
        )
    receipt.setdefault("schema", SCHEMA_VERSION)
    if not preserve_op_id:
        receipt["op_id"] = op_id
    receipt["job_id"] = job_id
    worker_exit = payload.get("exit_code")
    if receipt.get("ok") is True and receipt.get("completeness", {}).get("comprehensive", True):
        exit_code = 0
    elif isinstance(receipt.get("exit_code"), int) and not isinstance(receipt.get("exit_code"), bool):
        exit_code = int(receipt["exit_code"])
    elif isinstance(worker_exit, int) and not isinstance(worker_exit, bool) and worker_exit != 0:
        exit_code = worker_exit
    else:
        exit_code = 1
    return receipt, exit_code, classification


def bridge_cfg_from_args(
    args: argparse.Namespace, *, operation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stored = (operation or {}).get("bridge_route")
    if stored is not None or getattr(args, "target", None) is not None:
        from .bridge_target import resolve_named_bridge_config
        return resolve_named_bridge_config(args, stored_route=stored)
    return load_bridge_config(
        config_path=args.config,
        overrides={
            k: getattr(args, k, None)
            for k in (
                "queue",
                "key_file",
                "key_format",
                "lenovo_python",
                "lenovo_checkout",
                "shared_dell_dir",
                "shared_lenovo_dir",
                "wait",
                "poll",
                "job_timeout",
            )
        },
    )
def resolve_shared_dell_dir(args: argparse.Namespace) -> str | None:
    if getattr(args, "target", None) is not None:
        return bridge_cfg_from_args(args).get("shared_dell_dir")
    if getattr(args, "shared_dell_dir", None):
        return str(args.shared_dell_dir)
    if os.environ.get("T_GITLAB_SHARED_DELL_DIR"):
        return str(os.environ["T_GITLAB_SHARED_DELL_DIR"])
    cfg_path = Path(args.config) if getattr(args, "config", None) else default_config_path()
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and raw.get("shared_dell_dir"):
                return str(raw["shared_dell_dir"])
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
    return None
