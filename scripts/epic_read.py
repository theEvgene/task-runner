"""Dell-side signed one-job reader for one Jira epic batch.

Submits exactly one signed LAN bridge job that runs
``python scripts/epic_batch.py --epic <KEY>`` at the Lenovo checkout root,
then fetches and MAC-verifies the bounded JSON result. An existing job is
continued only through ``--job-id``; that path never publishes a job.

This module does not implement the Lenovo worker (`scripts/epic_batch.py` is
supplied separately) and does not change the queue, key, MAC, or worker
protocol.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_lan._foundation import bridge, bridge_wait  # noqa: E402
from t_lan.config import load_target_key, resolve_target_config  # noqa: E402
from t_lan.models import (  # noqa: E402
    EXIT_FAILED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNKNOWN,
    TLanError,
    build_next_actions,
    validate_job_id,
)
from t_lan.packing import prepare_short_command  # noqa: E402

SCHEMA = "epic-read/1"
COMMAND_LABEL = "epic-read"
WORKER_SCRIPT = "scripts/epic_batch.py"
EPIC_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class _ArgumentError(Exception):
    """Keep argparse failures structured and JSON-only."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _ArgumentError(message)


def validate_epic_key(raw: str) -> str:
    key = (raw or "").strip()
    if not key:
        raise TLanError("invalid_epic", "--epic requires a non-empty issue key", exit_code=EXIT_INVALID)
    if not EPIC_KEY_RE.fullmatch(key):
        raise TLanError(
            "invalid_epic",
            "--epic must be a safe Jira issue key token (letters, digits, '.', '_', '-')",
            exit_code=EXIT_INVALID,
        )
    return key


def build_run_argv(epic: str, cfg: dict[str, Any]) -> list[str]:
    """Exact Lenovo argv: configured python (or ``python``) runs the worker at repo root."""
    python_bin = str(cfg.get("lenovo_python") or "python")
    return [python_bin, WORKER_SCRIPT, "--epic", epic]


def _checkout(cfg: dict[str, Any]) -> str:
    checkout = str(cfg.get("lenovo_checkout") or "").strip()
    if not checkout:
        raise TLanError(
            "config_missing",
            f"Target {cfg.get('target')!r} requires a Lenovo checkout root path",
            exit_code=EXIT_INVALID,
            hint="Pass --lenovo-checkout <absolute Lenovo repo root> or configure lenovo_checkout",
        )
    try:
        absolute = PureWindowsPath(checkout).is_absolute()
    except (TypeError, ValueError):
        absolute = False
    if not absolute:
        raise TLanError(
            "invalid_lenovo_checkout",
            "Lenovo checkout root must be an absolute Windows path",
            exit_code=EXIT_INVALID,
        )
    return checkout


def build_command(epic: str, cfg: dict[str, Any]) -> dict[str, Any]:
    clean_epic = validate_epic_key(epic)
    checkout = _checkout(cfg)
    target = str(cfg["target"])
    argv = build_run_argv(clean_epic, cfg)
    try:
        prepared = prepare_short_command(
            command=None,
            argv_json=json.dumps(argv),
            dialect="powershell",
            timeout_seconds=int(cfg["job_timeout"]),
            target=target,
        )
    except TLanError:
        raise
    except Exception as exc:
        raise TLanError("epic_command_unsafe", f"Cannot render epic read command: {exc}", exit_code=EXIT_INVALID) from exc
    return {
        "epic": clean_epic,
        "argv": argv,
        "transport_command": prepared["transport_command"],
        "working_directory": checkout,
        "expected_working_directory": checkout,
    }


def _resume_command(*, job_id: str, epic: str | None, target: str, config: str | None) -> str:
    parts = ["python", "scripts/epic_read.py", "--job-id", job_id]
    if epic:
        parts.extend(["--epic", epic])
    if config:
        parts.extend(["--config", config])
    if target:
        parts.extend(["--target", target])
    return " ".join(parts)


def _resume_action(*, job_id: str, epic: str | None, target: str, config: str | None) -> dict[str, Any]:
    return {
        "kind": "resume",
        "command": _resume_command(job_id=job_id, epic=epic, target=target, config=config),
        "reason": "Continue reading the SAME signed job_id without resubmitting",
        "args": {"job_id": job_id, "epic": epic, "target": target},
    }


def _refused_error(*, job_id: str, target: str, detail: str) -> TLanError:
    status_obj = {"schema": bridge_wait.STATUS_SCHEMA, "jobId": job_id, "outcome": bridge_wait.REFUSED}
    return TLanError(
        "bridge_result_unverifiable",
        f"Signed queue result verification failed for job {job_id} on target {target!r}: {detail}",
        exit_code=EXIT_REFUSED,
        hint="Ask the queue owner to inspect queue integrity; never trust tampered files or resubmit",
        details={
            "target": target,
            "job_id": job_id,
            "mac_verified": False,
            "resubmit_performed": False,
            "lan_job_status": status_obj,
        },
    )


def fetch_payload(
    *,
    cfg: dict[str, Any],
    key: bytes,
    job_id: str,
    epic: str | None,
    resumed: bool,
    config: str | None,
) -> dict[str, Any]:
    """Fetch/verify one job; on expiry return unknown with the SAME job_id action."""
    target = str(cfg["target"])
    queue_dir = str(cfg["queue_dir"])
    try:
        return bridge.fetch_result(
            queue_dir,
            key,
            job_id,
            timeout_seconds=float(cfg["wait"]),
            poll_seconds=float(cfg["poll"]),
        )
    except bridge.FetchTimeout as exc:
        try:
            status_obj = bridge_wait.job_status(queue_dir, key, job_id)
        except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as status_exc:
            raise _refused_error(job_id=job_id, target=target, detail=str(status_exc)) from status_exc
        if status_obj.get("outcome") == bridge_wait.FINISHED:
            try:
                peeked = bridge_wait.peek_result(queue_dir, key, job_id)
            except bridge.ProtocolError as peek_exc:
                raise _refused_error(job_id=job_id, target=target, detail=str(peek_exc)) from peek_exc
            if peeked is not None:
                return peeked
        if status_obj.get("outcome") == bridge_wait.REFUSED:
            raise TLanError(
                "bridge_job_refused",
                f"Queue envelope for job {job_id} on target {target!r} failed MAC verification",
                exit_code=EXIT_REFUSED,
                hint="Ask the queue owner to inspect queue integrity; never trust tampered files or resubmit",
                details={
                    "target": target,
                    "job_id": job_id,
                    "mac_verified": False,
                    "resubmit_performed": False,
                    "lan_job_status": status_obj,
                },
            )
        raise TLanError(
            "bridge_fetch_timeout",
            f"Timed out waiting for Lenovo epic read job {job_id} (outcome={status_obj.get('outcome')}); do NOT resubmit",
            exit_code=EXIT_UNKNOWN,
            hint="Continue with the SAME job_id using `python scripts/epic_read.py --job-id <id>`; never submit a second job",
            next_actions=build_next_actions(
                [
                    _resume_action(job_id=job_id, epic=epic, target=target, config=config),
                ]
            ),
            details={
                "target": target,
                "job_id": job_id,
                "epic": epic,
                "resumed": resumed,
                "resubmit_performed": False,
                "lan_job_status": status_obj,
            },
        ) from exc
    except bridge.ProtocolError as exc:
        raise _refused_error(job_id=job_id, target=target, detail=str(exc)) from exc
    except (bridge.BridgeError, bridge.FileQueueError) as exc:
        raise TLanError(
            "bridge_fetch_failed",
            f"Cannot fetch or verify result for job {job_id}: {exc}",
            exit_code=EXIT_INVALID,
            details={"target": target, "job_id": job_id, "resubmit_performed": False},
        ) from exc


def _parse_worker_output(payload: dict[str, Any], max_output_bytes: int) -> dict[str, Any]:
    raw_stdout = payload.get("stdout")
    stdout = raw_stdout if isinstance(raw_stdout, str) else ""
    byte_len = len(stdout.encode("utf-8", errors="replace"))
    info: dict[str, Any] = {
        "parsed": None,
        "summary": None,
        "details": None,
        "meta": None,
        "stdout_bytes": byte_len,
        "oversize": byte_len > max_output_bytes or len(stdout) > max_output_bytes,
        "parse_error": None,
    }
    if info["oversize"]:
        info["parse_error"] = "worker stdout exceeds configured max_output_bytes"
        return info
    if not stdout.strip():
        info["parse_error"] = "worker stdout is empty"
        return info
    try:
        parsed = json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        info["parse_error"] = "worker stdout is not valid JSON"
        return info
    if not isinstance(parsed, dict):
        info["parse_error"] = "worker stdout JSON is not an object"
        return info
    info["parsed"] = parsed
    info["summary"] = parsed.get("summary")
    info["details"] = parsed.get("details")
    meta = {key: value for key, value in parsed.items() if key not in ("summary", "details")}
    info["meta"] = meta or None
    return info


def _worker_flag(value: Any) -> bool:
    """Treat true, non-empty lists/dicts, and non-empty strings as an asserted flag."""
    if value is True:
        return True
    if isinstance(value, (list, tuple, dict)):
        return len(value) > 0
    if isinstance(value, str):
        return bool(value.strip())
    return False


def _worker_flags(parsed: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Return (worker_failed, limit_exceeded, partial_failure) from flexible worker JSON."""
    if not isinstance(parsed, dict):
        return False, False, False
    status = str(parsed.get("status") or "").strip().lower()
    error = parsed.get("error")
    error_token = str(error.get("code") if isinstance(error, dict) else error or "").strip().lower()
    has_data = parsed.get("summary") is not None or parsed.get("details") is not None
    explicit_partial = (
        any(
            _worker_flag(parsed.get(name))
            for name in (
                "partial_failure",
                "partial_failures",
                "failed_sections",
                "partial",
                "incomplete",
                "degraded",
            )
        )
        or parsed.get("complete") is False
        or status in ("partial", "partial_failure", "partial-success", "incomplete")
    )
    worker_failed = parsed.get("ok") is False or explicit_partial
    partial = explicit_partial or (parsed.get("ok") is False and has_data)
    limit = (
        any(
            _worker_flag(parsed.get(name))
            for name in (
                "limit_exceeded",
                "limits_exceeded",
                "truncated",
                "details_truncated",
                "output_truncated",
                "archive_truncated",
            )
        )
        or status in ("limit_exceeded", "truncated", "too_large")
        or error_token in ("limit_exceeded", "output_limit_exceeded", "too_large", "truncated")
    )
    return worker_failed, limit, partial


def _exit_for_classification(classification: dict[str, Any], payload: dict[str, Any]) -> int:
    outcome = classification.get("outcome")
    if outcome == "success":
        return EXIT_OK
    if outcome in ("worker_failure", "worker_timeout", "truncated"):
        return EXIT_FAILED
    if payload.get("status") == "error":
        term = payload.get("termination")
        code = payload.get("exit_code")
        if term != "unknown" and isinstance(code, int) and not isinstance(code, bool):
            return EXIT_FAILED
    if outcome == "unknown_status":
        return EXIT_UNKNOWN
    return EXIT_FAILED


def _terminal_action(*, kind: str, job_id: str, epic: str | None, target: str, config: str | None, reason: str) -> dict[str, Any]:
    if kind == "read_result":
        return {
            "kind": "read_result",
            "command": _resume_command(job_id=job_id, epic=epic, target=target, config=config),
            "reason": reason,
            "args": {"job_id": job_id, "epic": epic, "target": target},
        }
    return {
        "kind": "new_job",
        "command": f"python scripts/epic_read.py --epic {epic or '<KEY>'}",
        "reason": reason,
        "args": {"epic": epic, "target": target},
    }


def build_result(
    *,
    payload: dict[str, Any],
    cfg: dict[str, Any],
    job_id: str,
    epic: str | None,
    resumed: bool,
    config: str | None,
) -> tuple[dict[str, Any], int]:
    target = str(cfg["target"])
    max_output = int(cfg["max_output"])
    base_classification = dict(bridge_wait.classify_result(payload))
    lan_status = bridge_wait.status_from_result(payload)
    parsed_info = _parse_worker_output(payload, max_output)
    worker_failed, worker_limit, partial = _worker_flags(parsed_info["parsed"])
    transport_truncated = bool(payload.get("output_truncated"))

    outcome = str(base_classification.get("outcome") or "unknown_status")
    error_code: str | None = None
    detail: str | None = None
    hint: str | None = None
    limit_exceeded = transport_truncated or parsed_info["oversize"] or worker_limit
    partial_failure = partial
    exit_code = _exit_for_classification(base_classification, payload)

    if outcome == "success":
        if parsed_info["oversize"]:
            outcome = "limit_exceeded"
            error_code = "epic_limit_exceeded"
            detail = "Verified worker output exceeds configured max_output_bytes"
            hint = "Request a bounded archive/summary from the worker or raise --max-output (<= 262144), then use a NEW job id"
            exit_code = EXIT_FAILED
        elif parsed_info["parsed"] is None:
            outcome = "unknown_receipt"
            error_code = "epic_invalid_result"
            detail = parsed_info["parse_error"] or "Worker stdout is not a usable JSON object"
            hint = "Inspect the verified worker result; never treat unparsable output as success"
            exit_code = EXIT_FAILED
        elif worker_limit:
            outcome = "limit_exceeded"
            error_code = "epic_limit_exceeded"
            detail = "Worker reported a size/detail limit was exceeded; result is incomplete"
            hint = "Use addressable detail references or request a larger/archive output with a NEW job id"
            exit_code = EXIT_FAILED
        elif worker_failed or partial_failure:
            if partial_failure:
                outcome = "partial_failure"
                error_code = "epic_partial_failure"
                detail = "Worker reported partial failure; bounded summary/details are preserved"
            else:
                outcome = "worker_failure"
                error_code = "epic_worker_failure"
                detail = "Worker reported failure in its JSON result"
            hint = "Inspect summary/details and the failed section, then use a NEW job id after correcting the cause"
            exit_code = EXIT_FAILED
        else:
            exit_code = EXIT_OK
    else:
        if transport_truncated:
            limit_exceeded = True
            error_code = "epic_limit_exceeded"
            detail = "Verified worker envelope reports output truncated (limit exceeded)"
            hint = "Use a bounded summary/archive or retry with a larger --max-output using a NEW job id"
        elif outcome == "worker_timeout":
            error_code = "worker_timeout"
            detail = "Worker reported its own execution timeout"
            hint = "Use a NEW job id only after reducing work or raising the bounded job timeout"
        elif outcome == "worker_failure":
            error_code = "epic_worker_failure"
            detail = "Worker exited nonzero or returned terminal failure"
            hint = "Inspect the verified failure before any NEW job id"
        elif outcome == "unknown_status":
            error_code = "worker_status_unknown"
            detail = "Verified envelope carries an unrecognized worker status"
            hint = "Inspect the original worker result; do not treat as success"
        else:
            error_code = "epic_worker_failure"
            detail = str(base_classification.get("detail") or "Worker result is not a success")
        if parsed_info["parse_error"] and parsed_info["parsed"] is None:
            detail = f"{detail}; {parsed_info['parse_error']}"
        exit_code = _exit_for_classification(base_classification, payload)
        if exit_code == EXIT_OK:
            exit_code = EXIT_FAILED

    final_classification = dict(base_classification)
    if outcome != base_classification.get("outcome"):
        final_classification.update(
            {
                "outcome": outcome,
                "detail": detail or str(base_classification.get("detail") or ""),
                "action": hint or str(base_classification.get("action") or ""),
            }
        )
    ok = outcome == "success" and exit_code == EXIT_OK
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "ok": ok,
        "exit_code": exit_code,
        "command": COMMAND_LABEL,
        "epic": epic,
        "target": target,
        "job_id": job_id,
        "resumed": resumed,
        "mac_verified": True,
        "summary": parsed_info["summary"],
        "details": parsed_info["details"],
        "partial_failure": bool(partial_failure),
        "limit_exceeded": bool(limit_exceeded),
        "stdout_bytes": parsed_info["stdout_bytes"],
        "max_output_bytes": max_output,
        "classification": final_classification,
        "lan_job_status": lan_status,
        "next_actions": [],
    }
    if parsed_info["meta"] is not None:
        result["worker_meta"] = parsed_info["meta"]
    if not ok:
        result["error"] = {
            "code": error_code or "epic_worker_failure",
            "message": detail or "Epic read did not complete successfully",
            "hint": hint,
            "details": {
                "target": target,
                "job_id": job_id,
                "epic": epic,
                "partial_failure": bool(partial_failure),
                "limit_exceeded": bool(limit_exceeded),
                "stdout_bytes": parsed_info["stdout_bytes"],
                "max_output_bytes": max_output,
                "classification": final_classification,
            },
        }
        reason = hint or "Inspect the verified terminal result without blindly resubmitting"
        actions = [_terminal_action(kind="read_result", job_id=job_id, epic=epic, target=target, config=config, reason=reason)]
        if outcome in ("partial_failure", "worker_failure", "limit_exceeded", "unknown_receipt", "worker_timeout", "unknown_status"):
            actions.append(
                _terminal_action(
                    kind="new_job",
                    job_id=job_id,
                    epic=epic,
                    target=target,
                    config=config,
                    reason="Start a NEW job id only after addressing the verified failure",
                )
            )
        result["next_actions"] = build_next_actions(actions)
    return result, exit_code


def _error_output(
    exc: TLanError,
    *,
    epic: str | None,
    target: str | None,
    job_id: str | None,
    resumed: bool,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": SCHEMA,
        "command": COMMAND_LABEL,
        "epic": epic,
        "target": target,
        "job_id": job_id,
        "resumed": resumed,
        "mac_verified": False,
    }
    data.update(exc.to_dict())
    details = (data.get("error") or {}).get("details") or {}
    if "resubmit_performed" in details:
        data["resubmit_performed"] = details["resubmit_performed"]
    return data


def _plan_output(
    *,
    cmd: dict[str, Any],
    cfg: dict[str, Any],
    resumed_job_id: str | None,
) -> dict[str, Any]:
    payload = {
        "schema": SCHEMA,
        "ok": True,
        "exit_code": EXIT_OK,
        "command": COMMAND_LABEL,
        "planned": True,
        "epic": cmd["epic"],
        "target": cfg["target"],
        "job_id": resumed_job_id,
        "resumed": bool(resumed_job_id),
        "dialect": "powershell",
        "argv": cmd["argv"],
        "transport_command": cmd["transport_command"],
        "working_directory": cmd["working_directory"],
        "expected_working_directory": cmd["expected_working_directory"],
        "timeout_seconds": int(cfg["job_timeout"]),
        "max_output_bytes": int(cfg["max_output"]),
        "queue_dir": cfg["queue_dir"],
        "resubmit_performed": False,
        "next_actions": [],
    }
    return payload


def _submit_job(
    *,
    cfg: dict[str, Any],
    key: bytes,
    cmd: dict[str, Any],
) -> str:
    target = str(cfg["target"])
    queue_dir = Path(str(cfg["queue_dir"]))
    jobs_dir = queue_dir / "jobs"
    results_dir = queue_dir / "results"
    if not queue_dir.is_dir() or not jobs_dir.is_dir() or not results_dir.is_dir():
        raise TLanError(
            "queue_missing",
            f"Queue directories jobs/results unavailable for target {target!r} at {queue_dir}",
            exit_code=EXIT_INVALID,
            hint="Verify queue mount/directory for this target; nothing was submitted",
            details={"target": target, "resubmit_performed": False},
        )
    job_id = bridge.generate_job_id()
    try:
        payload = bridge.build_job_payload(
            job_id=job_id,
            command=cmd["transport_command"],
            working_directory=cmd["working_directory"],
            timeout_seconds=int(cfg["job_timeout"]),
            max_output_bytes=int(cfg["max_output"]),
            return_files=[],
            dialect="powershell",
            expected_working_directory=cmd["expected_working_directory"],
        )
        sealed = bridge.seal(payload, key)
    except (bridge.BridgeError, bridge.ProtocolError, ValueError) as exc:
        raise TLanError(
            "bridge_build_failed",
            f"Cannot build/seal epic read job payload: {exc}",
            exit_code=EXIT_INVALID,
            details={"target": target, "resubmit_performed": False},
        ) from exc
    try:
        bridge.publish(str(jobs_dir), job_id, sealed)
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, ValueError, OSError) as exc:
        raise TLanError(
            "bridge_submit_failed",
            f"Signed queue publish failed for epic read job: {exc}",
            exit_code=EXIT_INVALID,
            details={"target": target, "job_id": job_id, "resubmit_performed": False},
        ) from exc
    return job_id


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="epic_read.py", description="Run one signed Lenovo epic batch read job and resume by job_id.")
    parser.add_argument("--epic", help="Jira epic key passed to scripts/epic_batch.py")
    parser.add_argument("--job-id", help="Existing 32-hex signed job id to fetch; never resubmits")
    parser.add_argument("--config", help="Path to single-target or multi-target LAN config JSON")
    parser.add_argument("--target", help="Configured isolated queue/worker target name")
    parser.add_argument("--queue", help="Queue directory override")
    parser.add_argument("--key-file", help="32-byte HMAC key path outside queue/repo")
    parser.add_argument("--key-format", choices=("raw", "base64"), help="Key file encoding")
    parser.add_argument("--lenovo-checkout", help="Absolute Lenovo checkout root (repo root)")
    parser.add_argument("--lenovo-python", help="Lenovo Python executable path (default: python)")
    parser.add_argument("--wait", type=float, help="Total result wait timeout in seconds")
    parser.add_argument("--poll", type=float, help="Result polling interval in seconds")
    parser.add_argument("--job-timeout", type=int, help="Per-job execution cap (1..600s)")
    parser.add_argument("--max-output", type=int, help="Worker max stdout/stderr bytes (1..262144)")
    parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true", help="Preview without queue or key access")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _ArgumentError as exc:
        print(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "ok": False,
                    "exit_code": EXIT_INVALID,
                    "command": COMMAND_LABEL,
                    "error": {"code": "invalid_cli_args", "message": str(exc), "hint": None, "details": {}},
                    "next_actions": [],
                },
                ensure_ascii=True,
                separators=(",", ":"),
            )
        )
        return EXIT_INVALID

    epic: str | None = None
    target_name: str | None = args.target
    job_id: str | None = None
    resumed = False
    config_path = args.config
    try:
        if args.epic is not None:
            epic = validate_epic_key(args.epic)
        if args.job_id is not None:
            job_id = validate_job_id(args.job_id)
            resumed = True
        if not epic and not job_id:
            raise TLanError(
                "epic_or_job_id_required",
                "Pass --epic <KEY> to submit one job or --job-id <32hex> to continue an existing job",
                exit_code=EXIT_INVALID,
            )
        if args.plan and args.job_id is not None:
            raise TLanError(
                "plan_unsupported_for_job_id",
                "--plan previews a new epic submission and cannot be combined with --job-id",
                exit_code=EXIT_INVALID,
            )

        overrides = {
            "queue": args.queue,
            "key_file": args.key_file,
            "key_format": args.key_format,
            "lenovo_checkout": args.lenovo_checkout,
            "lenovo_python": args.lenovo_python,
            "wait": args.wait,
            "poll": args.poll,
            "job_timeout": args.job_timeout,
            "max_output": args.max_output,
        }
        cfg = resolve_target_config(
            config_path=config_path,
            target=args.target,
            overrides=overrides,
            require_worker_checkout=(job_id is None),
        )
        target_name = str(cfg["target"])
        cmd: dict[str, Any] | None = None
        if job_id is None and epic is not None:
            cmd = build_command(epic, cfg)

        if args.plan:
            assert cmd is not None
            payload = _plan_output(cmd=cmd, cfg=cfg, resumed_job_id=None)
            print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
            return EXIT_OK

        key = load_target_key(cfg)
        if job_id is None:
            assert cmd is not None
            job_id = _submit_job(cfg=cfg, key=key, cmd=cmd)

        payload = fetch_payload(
            cfg=cfg,
            key=key,
            job_id=job_id,
            epic=epic,
            resumed=resumed,
            config=config_path,
        )
        result, exit_code = build_result(
            payload=payload,
            cfg=cfg,
            job_id=job_id,
            epic=epic,
            resumed=resumed,
            config=config_path,
        )
    except TLanError as exc:
        target_for_error = target_name
        if exc.details and isinstance(exc.details, dict) and exc.details.get("target"):
            target_for_error = str(exc.details["target"])
        job_for_error = job_id
        if exc.details and isinstance(exc.details, dict) and exc.details.get("job_id"):
            job_for_error = str(exc.details["job_id"])
        data = _error_output(
            exc,
            epic=epic,
            target=target_for_error,
            job_id=job_for_error,
            resumed=resumed,
        )
        print(json.dumps(data, ensure_ascii=True, separators=(",", ":")))
        return exc.exit_code
    except (OSError, ValueError) as exc:
        err = TLanError("epic_read_failed", f"Epic read failed: {exc}", exit_code=EXIT_INVALID)
        data = _error_output(err, epic=epic, target=target_name, job_id=job_id, resumed=resumed)
        print(json.dumps(data, ensure_ascii=True, separators=(",", ":")))
        return EXIT_INVALID

    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
