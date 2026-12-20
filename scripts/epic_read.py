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
from epic_result import (  # noqa: E402
    COMMAND_LABEL,
    SCHEMA,
    _exit_for_classification,
    _parse_worker_output,
    _resume_action,
    _resume_command,
    _terminal_action,
    _worker_flag,
    _worker_flags,
    build_result,
)

WORKER_SCRIPT = "scripts/epic_batch.py"
WORKER_DEFAULT_MAX_BYTES = 60000
WORKER_MIN_MAX_BYTES = 1024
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
    """Exact Lenovo argv: configured python (or ``python``) runs the worker at repo root.

    New jobs whose capture limit is below the worker default pass the same
    byte budget as ``--max-bytes`` so the worker output fits the signed job
    limit. Limits below the worker minimum are rejected before submission.
    """
    python_bin = str(cfg.get("lenovo_python") or "python")
    max_output = int(cfg.get("max_output", 65536))
    if max_output < WORKER_MIN_MAX_BYTES:
        raise TLanError(
            "invalid_max_output",
            f"--max-output for a new epic read job must be at least {WORKER_MIN_MAX_BYTES} bytes (got {max_output})",
            exit_code=EXIT_INVALID,
            hint="Raise --max-output (or target max_output_bytes) to at least 1024; resume --job-id still accepts lower read limits",
            details={"max_output_bytes": max_output, "min_max_output_bytes": WORKER_MIN_MAX_BYTES},
        )
    argv = [python_bin, WORKER_SCRIPT, "--epic", epic]
    if max_output < WORKER_DEFAULT_MAX_BYTES:
        argv.extend(["--max-bytes", str(max_output)])
    return argv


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
