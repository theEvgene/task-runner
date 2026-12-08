"""Dell-side signed LAN bridge transport for running t-gitlab operations on Lenovo."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from .bridge_route import check_operation_route, route_fields, public_result
from .bridge_readback import mask_in_flight_unknown, normalize_fetched_reply, terminal_failure
from .bridge_stage import (
    CONFIG_SCHEMA,
    MUTATING_COMMANDS,
    _cleanup_staged_files,
    _load_key_checked,
    _parse_receipt_from_payload,
    _stage_text_file,
    bridge,
    bridge_wait,
    build_lenovo_argv,
    default_config_path,
    load_bridge_config,
    stage_binary_file,
)
from .models import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
)
from .state import (
    cached_discussion_read,
    completed_result,
    StateStore,
    compute_op_request_digest,
    generate_op_id,
    operation_matches_request,
)

import shell_command as shell_cmd  # noqa: E402

__all__ = [
    "CONFIG_SCHEMA",
    "MUTATING_COMMANDS",
    "build_lenovo_argv",
    "default_config_path",
    "execute_via_bridge",
    "fetch_and_reconcile_job",
    "fetch_pending_reconcile_job",
    "load_bridge_config",
    "mask_in_flight_unknown",
    "reconcile_via_bridge",
    "stage_binary_file",
]


def execute_via_bridge(*, command, params, cfg, store, op_id=None):
    """Dispatch a Dell-owned CI wait or the existing single signed operation."""
    clean_id = op_id or generate_op_id(command)
    existing = store.get_operation(clean_id)
    if command == "ci-wait" and not params.get("plan") and (
        not existing or existing.get("ci_monitor") is not None or not existing.get("job_id")
    ):
        from .bridge_ci_monitor import monitor_bridge_ci
        return monitor_bridge_ci(params=params, cfg=cfg, store=store, op_id=clean_id,
                                 run_once=_execute_via_bridge_once)
    return _execute_via_bridge_once(command=command, params=params, cfg=cfg, store=store, op_id=clean_id)


def _execute_via_bridge_once(
    *,
    command: str,
    params: dict[str, Any],
    cfg: dict[str, Any],
    store: StateStore,
    op_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Submit or resume one signed LAN bridge operation without duplicate writes."""
    if command == "job-artifacts" and not params.get("plan") and not (
        cfg.get("shared_dell_dir") and cfg.get("shared_lenovo_dir")
    ):
        raise TGitlabError("shared_dir_required", "Binary artifact export requires the configured shared LAN directory",
                           exit_code=EXIT_INVALID)
    clean_op_id = op_id or generate_op_id(command)
    digest = compute_op_request_digest(command, params)
    queue_dir = Path(str(cfg["queue_dir"]))
    jobs_dir = queue_dir / "jobs"
    results_dir = queue_dir / "results"
    fetch_job_id: str | None = None

    with store.operation_lock(clean_op_id):
        existing = store.get_operation(clean_op_id)
        check_operation_route(existing, cfg)
        reserved_job_id: str | None = None

        if existing:
            if not operation_matches_request(existing, command, params):
                raise TGitlabError(
                    "op_id_request_mismatch",
                    f"--op-id {clean_op_id} is already bound to a different request payload",
                    exit_code=EXIT_INVALID,
                    hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                )
            cached = cached_discussion_read(existing)
            if cached is not None:
                return public_result(cached[0], cfg), cached[1]
            if existing.get("status") == "completed" and (command == "reply" or isinstance(existing.get("result"), dict)):
                try:
                    result = completed_result(existing)
                    if command == "job-artifacts":
                        from .job_artifacts import verify_shared_manifest
                        result = verify_shared_manifest(result, params, Path(cfg["shared_dell_dir"]) / "t-gitlab-chunks")
                        result["historical_receipt"] = True
                    return public_result({**result, "resumed": True}, cfg), EXIT_OK
                except TGitlabError as exc:
                    if exc.code != "reply_identity_unconfirmed":
                        raise
                    return reconcile_via_bridge(op_record={**existing, "status": "unknown"}, cfg=cfg, store=store, original_could_run=False)
            if existing.get("status") == "failed":
                raise terminal_failure(existing, clean_op_id, command in MUTATING_COMMANDS)
            if existing.get("job_id"):
                reserved_job_id = str(existing["job_id"])
                job_file = jobs_dir / f"{reserved_job_id}.json"
                res_file = results_dir / f"{reserved_job_id}.json"
                if job_file.is_file() or res_file.is_file() or existing.get("status") not in ("submitting", "submit_failed"):
                    if existing.get("status") == "submitting":
                        store.upsert_operation(clean_op_id, {"status": "submitted", "job_id": reserved_job_id})
                    fetch_job_id = reserved_job_id
                else:
                    # Crash after durable reservation before publish succeeded; reuse same reserved_job_id.
                    _cleanup_staged_files(existing.get("staged_files"))
            elif existing.get("status") == "submitting":
                store.upsert_operation(clean_op_id, {"original_could_run": True})
                raise TGitlabError(
                    "op_id_unknown_in_flight",
                    f"--op-id {clean_op_id} is in 'submitting' without a persisted job_id; cannot prove it was not published",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    hint=f"Run `t-gitlab resume --op-id {clean_op_id}` to inspect readback without resubmitting",
                    next_actions=(
                        [
                            {
                                "kind": "resume",
                                "command": f"t-gitlab resume --op-id {clean_op_id}",
                                "reason": "Inspect readback without submitting a duplicate job",
                                "args": {"op_id": clean_op_id},
                            }
                        ]
                        if command in MUTATING_COMMANDS
                        else []
                    ),
                    details={"op_id": clean_op_id, "status": "submitting"},
                )

        key = _load_key_checked(cfg)
        if fetch_job_id is None:
            if command in ("pipeline-verify", "ci-wait") and not params.get("plan"):
                default_interval = 5 if command == "pipeline-verify" else 10
                sleep_budget = (params.get("max_polls", 1) - 1) * params.get("interval_seconds", default_interval)
                if sleep_budget > 0 and sleep_budget + 30 > cfg["job_timeout"]:
                    raise TGitlabError(
                        "bridge_poll_budget_exceeded",
                        "Polling sleeps plus 30 seconds for reads and receipt exceed the worker timeout",
                        exit_code=EXIT_INVALID,
                        hint="Reduce polling or increase --job-timeout",
                    )
            reserved_job_id = reserved_job_id or bridge.generate_job_id()
            staged_paths: list[Path] = []
            argv, receipt_script = build_lenovo_argv(
                command,
                {**params, "op_id": clean_op_id},
                cfg,
                clean_op_id,
                staged_out=staged_paths,
            )
            try:
                ps_cmd = shell_cmd.build_for_transport(argv, "powershell")
                bridge._syn.enforce(ps_cmd, "powershell", bridge.BridgeError)
                payload = bridge.build_job_payload(
                    job_id=reserved_job_id,
                    command=ps_cmd,
                    working_directory=str(cfg["lenovo_checkout"]),
                    timeout_seconds=int(cfg["job_timeout"]),
                    max_output_bytes=int(cfg["max_output"]),
                    dialect="powershell",
                    receipt_script_path=receipt_script,
                    expected_working_directory=str(cfg["lenovo_checkout"]),
                )
                sealed_job = bridge.seal(payload, key)
            except (shell_cmd.ShellDialectError, bridge.BridgeError, bridge.ProtocolError, ValueError) as exc:
                _cleanup_staged_files(staged_paths)
                raise TGitlabError("bridge_command_unsafe", f"Command cannot pass bridge queue gate: {exc}", exit_code=EXIT_INVALID) from exc

            store.upsert_operation(
                clean_op_id,
                {
                    "command": command,
                    "mode": "bridge",
                    **route_fields(cfg),
                    "params": params,
                    "request_digest": digest,
                    "job_id": reserved_job_id,
                    "status": "submitting",
                    "staged_files": [str(p) for p in staged_paths],
                    "target": params.get("url") or params.get("project") or "",
                },
            )

            job_file = jobs_dir / f"{reserved_job_id}.json"
            try:
                bridge.publish(str(jobs_dir), reserved_job_id, sealed_job)
            except bridge.JobExistsError:
                pass
            except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, ValueError, OSError) as exc:
                if not job_file.is_file():
                    _cleanup_staged_files(staged_paths)
                    store.upsert_operation(
                        clean_op_id,
                        {"status": "submit_failed", "job_id": reserved_job_id, "staged_files": [], "error": str(exc)},
                    )
                    raise TGitlabError("bridge_submit_failed", f"Signed queue submit failed: {exc}", exit_code=EXIT_INVALID) from exc

            store.upsert_operation(clean_op_id, {"status": "submitted", "job_id": reserved_job_id})
            fetch_job_id = reserved_job_id

    return fetch_and_reconcile_job(job_id=fetch_job_id, op_id=clean_op_id, cfg=cfg, store=store, key=key)


def fetch_and_reconcile_job(
    *,
    job_id: str,
    op_id: str,
    cfg: dict[str, Any],
    store: StateStore,
    key: bytes | None = None,
) -> tuple[dict[str, Any], int]:
    """Re-read result for job_id without ever submitting a duplicate job."""
    existing = store.get_operation(op_id)
    check_operation_route(existing, cfg)
    existing = existing or {}
    loaded_key = key or _load_key_checked(cfg)
    staged_files = list(existing.get("staged_files") or [])

    try:
        payload = bridge.fetch_result(
            str(cfg["queue_dir"]),
            loaded_key,
            job_id,
            timeout_seconds=float(cfg["wait"]),
            poll_seconds=float(cfg["poll"]),
        )
    except bridge.FetchTimeout as exc:
        status_obj = bridge_wait.job_status(str(cfg["queue_dir"]), loaded_key, job_id)
        if status_obj.get("outcome") == bridge_wait.FINISHED:
            peeked = bridge_wait.peek_result(str(cfg["queue_dir"]), loaded_key, job_id)
            if peeked is not None:
                payload = peeked
            else:
                store.upsert_operation(op_id, {"status": "unknown", "job_id": job_id, "lan_job_status": status_obj, "last_error": str(exc)})
                raise TGitlabError(
                    "bridge_fetch_timeout",
                    f"Timed out waiting for job {job_id}",
                    exit_code=EXIT_UNKNOWN,
                    details={"op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
                ) from exc
        elif status_obj.get("outcome") == bridge_wait.REFUSED:
            _cleanup_staged_files(staged_files)
            store.upsert_operation(
                op_id,
                {"status": "failed", "terminal_outcome": "refused", "job_id": job_id, "staged_files": [], "lan_job_status": status_obj},
            )
            raise TGitlabError(
                "bridge_job_refused",
                f"Signed queue entry for job {job_id} failed verification on fetch",
                exit_code=EXIT_INVALID,
                details={"op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
            ) from exc
        else:
            store.upsert_operation(op_id, {"status": "unknown", "job_id": job_id, "lan_job_status": status_obj, "last_error": str(exc)})
            raise TGitlabError(
                "bridge_fetch_timeout",
                f"Timed out waiting for Lenovo result for op_id={op_id}, job_id={job_id} ({status_obj.get('outcome')}); do NOT resubmit",
                exit_code=EXIT_UNKNOWN,
                hint=f"Run `t-gitlab resume --op-id {op_id}` to fetch/reconcile without duplicate writes",
                next_actions=build_next_actions(
                    [
                        {
                            "kind": "resume",
                            "command": f"t-gitlab resume --op-id {op_id}",
                            "reason": "Re-read the same signed job or reconcile without duplicate write",
                            "args": {"op_id": op_id},
                        }
                    ]
                ),
                details={"op_id": op_id, "job_id": job_id, "lan_job_status": status_obj},
            ) from exc
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as exc:
        store.upsert_operation(op_id, {"status": "unknown", "job_id": job_id, "last_error": str(exc)})
        raise TGitlabError("bridge_fetch_failed", f"Failed verifying bridge result: {exc}", exit_code=EXIT_UNKNOWN) from exc

    try:
        receipt, exit_code, classification = _parse_receipt_from_payload(payload, job_id, op_id, preserve_op_id=existing.get("command") == "reply")
    except TGitlabError as parse_err:
        _cleanup_staged_files(staged_files)
        term_outcome = (parse_err.details or {}).get("classification", {}).get("outcome") or parse_err.code
        store.upsert_operation(
            op_id,
            {
                "status": "failed",
                "terminal_outcome": term_outcome,
                "error_code": parse_err.code,
                "job_id": job_id,
                "staged_files": [],
            },
        )
        raise

    receipt, exit_code = normalize_fetched_reply(existing, receipt, exit_code)
    if existing.get("command") == "job-artifacts" and exit_code == EXIT_OK:
        from .job_artifacts import verify_shared_manifest
        try:
            receipt = verify_shared_manifest(receipt, existing["params"], Path(cfg["shared_dell_dir"]) / "t-gitlab-chunks")
        except TGitlabError as exc:
            receipt = {"command": "job-artifacts", **exc.to_dict()}
            exit_code = exc.exit_code
    receipt.setdefault("op_id", op_id)
    receipt = public_result(receipt, cfg)
    _cleanup_staged_files(staged_files)
    store.upsert_operation(
        op_id,
        {
            "status": "completed" if exit_code == 0 else ("unknown" if exit_code in (EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION) else "failed"),
            "original_could_run": False if exit_code == 0 else bool(existing.get("original_could_run")),
            "terminal_outcome": classification["outcome"],
            "job_id": job_id,
            "staged_files": [],
            "result_summary": {"ok": receipt.get("ok"), "exit_code": exit_code},
            "result": receipt,
        },
    )
    return receipt, exit_code


def _finalize_reconcile_result(
    *,
    payload: dict[str, Any],
    rec_job_id: str,
    op_id: str,
    cmd: str,
    could_run: bool,
    staged: list[str] | list[Path],
    store: StateStore,
) -> tuple[dict[str, Any], int]:
    _cleanup_staged_files(staged)
    try:
        receipt, exit_code, _ = _parse_receipt_from_payload(payload, rec_job_id, op_id, preserve_op_id=cmd == "reply")
    except TGitlabError:
        store.upsert_operation(op_id, {"reconcile_job_id": None, "reconcile_staged_files": []})
        raise
    if cmd == "reply":
        receipt, exit_code = normalize_fetched_reply(store.get_operation(op_id) or {"command": cmd, "op_id": op_id}, receipt, exit_code)
        receipt.setdefault("op_id", op_id)
    route = (store.get_operation(op_id) or {}).get("bridge_route") or {}
    receipt = public_result(receipt, {"bridge_target": route.get("target")})
    receipt["resumed"] = True
    receipt["reconcile_job_id"] = rec_job_id
    if exit_code == EXIT_OK:
        store.upsert_operation(op_id, {"status": "completed", "original_could_run": False, "result": receipt, "result_summary": {"ok": receipt.get("ok"), "exit_code": 0}, "reconcile_job_id": None, "reconcile_staged_files": []})
    else:
        if could_run and (receipt.get("applied") is False or
                          (exit_code == EXIT_UNKNOWN_MUTATION and receipt.get("applied") is None)):
            receipt = mask_in_flight_unknown(op_id, cmd, receipt)
            exit_code = EXIT_UNKNOWN_MUTATION
        store.upsert_operation(op_id, {"status": "unknown", "original_could_run": could_run, "error_code": (receipt.get("error") or {}).get("code"), "reconcile_job_id": None, "reconcile_staged_files": []})
    return receipt, exit_code


def fetch_pending_reconcile_job(
    *,
    rec_job_id: str,
    op_record: dict[str, Any],
    cfg: dict[str, Any],
    store: StateStore,
    key: bytes | None = None,
    original_could_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Poll/fetch an already submitted read-only reconcile job without creating a duplicate job."""
    check_operation_route(store.get_operation(op_record["op_id"]) or op_record, cfg)
    loaded_key = key or _load_key_checked(cfg)
    op_id, cmd = str(op_record.get("op_id") or ""), str(op_record.get("command") or "")
    staged = list(op_record.get("reconcile_staged_files") or [])
    could_run = bool(original_could_run or op_record.get("original_could_run") or (op_record.get("mode") == "bridge" and op_record.get("status") in ("submitting", "submitted", "unknown") and not op_record.get("job_id")))
    try:
        payload = bridge.fetch_result(str(cfg["queue_dir"]), loaded_key, rec_job_id, timeout_seconds=float(cfg["wait"]), poll_seconds=float(cfg["poll"]))
    except bridge.FetchTimeout as exc:
        status_obj = bridge_wait.job_status(str(cfg["queue_dir"]), loaded_key, rec_job_id)
        if status_obj.get("outcome") == bridge_wait.FINISHED:
            peeked = bridge_wait.peek_result(str(cfg["queue_dir"]), loaded_key, rec_job_id)
            if peeked is not None:
                return _finalize_reconcile_result(payload=peeked, rec_job_id=rec_job_id, op_id=op_id, cmd=cmd, could_run=could_run, staged=staged, store=store)
        elif status_obj.get("outcome") == bridge_wait.REFUSED:
            _cleanup_staged_files(staged)
            store.upsert_operation(op_id, {"reconcile_job_id": None, "reconcile_staged_files": [], "lan_reconcile_status": status_obj})
            raise TGitlabError("bridge_job_refused", f"Signed queue entry for reconcile job {rec_job_id} failed verification on fetch", exit_code=EXIT_INVALID, details={"op_id": op_id, "reconcile_job_id": rec_job_id, "lan_job_status": status_obj}) from exc
        store.upsert_operation(op_id, {"status": "unknown", "reconcile_job_id": rec_job_id, "lan_reconcile_status": status_obj, "last_error": str(exc)})
        raise TGitlabError("bridge_reconcile_timeout", f"Timed out waiting for read-only reconcile job {rec_job_id} for op_id={op_id}", exit_code=EXIT_UNKNOWN, hint=f"Run `t-gitlab resume --op-id {op_id}` to fetch the pending reconcile job without duplicate writes", details={"op_id": op_id, "reconcile_job_id": rec_job_id, "lan_job_status": status_obj}) from exc
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError) as exc:
        store.upsert_operation(op_id, {"reconcile_job_id": rec_job_id, "last_error": str(exc)})
        raise TGitlabError("bridge_reconcile_failed", f"Failed fetching reconcile job {rec_job_id}: {exc}", exit_code=EXIT_UNKNOWN_MUTATION, details={"op_id": op_id, "reconcile_job_id": rec_job_id}) from exc
    return _finalize_reconcile_result(payload=payload, rec_job_id=rec_job_id, op_id=op_id, cmd=cmd, could_run=could_run, staged=staged, store=store)


def reconcile_via_bridge(
    *,
    op_record: dict[str, Any],
    cfg: dict[str, Any],
    store: StateStore,
    original_could_run: bool = False,
) -> tuple[dict[str, Any], int]:
    """Dispatch a read-only Lenovo reconciliation job over the signed queue when worker died or timed out."""
    op_id, cmd = str(op_record.get("op_id") or ""), str(op_record.get("command") or "")
    if cmd not in MUTATING_COMMANDS:
        raise TGitlabError("reconcile_unsupported", f"Command {cmd!r} is not a reconcilable mutation", exit_code=EXIT_UNKNOWN_MUTATION)
    could_run = bool(original_could_run or op_record.get("original_could_run") or (op_record.get("mode") == "bridge" and op_record.get("status") in ("submitting", "submitted", "unknown") and not op_record.get("job_id")))
    check_operation_route(store.get_operation(op_id) or op_record, cfg)
    key = _load_key_checked(cfg)
    snapshot = {"op_id": op_id, "command": cmd, "params": op_record.get("params") or {}, "pre_write": op_record.get("pre_write") or {}}
    snap_json = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    staged_paths: list[Path] = []
    rec_params: dict[str, Any] = {"op_id": op_id}
    if cfg.get("shared_dell_dir") and cfg.get("shared_lenovo_dir"):
        dell_txt, lenovo_txt = _stage_text_file(content=snap_json, prefix="reconcile", cfg=cfg, op_id=op_id)
        staged_paths.append(dell_txt)
        rec_params["reconcile_file"] = lenovo_txt
    else:
        rec_params["reconcile_b64"] = base64.urlsafe_b64encode(snap_json.encode("utf-8")).decode("ascii")

    argv, receipt_script = build_lenovo_argv("resume", rec_params, cfg, op_id)
    try:
        ps_cmd = shell_cmd.build_for_transport(argv, "powershell")
    except shell_cmd.ShellDialectError as exc:
        _cleanup_staged_files(staged_paths)
        raise TGitlabError("bridge_command_unsafe", f"Reconcile command failed syntax gate: {exc}", exit_code=EXIT_UNKNOWN_MUTATION) from exc
    try:
        rec_job_id = bridge.submit_job(str(cfg["queue_dir"]), key, ps_cmd, str(cfg["lenovo_checkout"]), timeout_seconds=int(cfg["job_timeout"]), max_output_bytes=int(cfg["max_output"]), dialect="powershell", receipt_script_path=receipt_script, expected_working_directory=str(cfg["lenovo_checkout"]))
    except (bridge.BridgeError, bridge.FileQueueError, bridge.ProtocolError, ValueError) as exc:
        _cleanup_staged_files(staged_paths)
        raise TGitlabError("bridge_reconcile_submit_failed", f"Failed submitting read-only reconcile job: {exc}", exit_code=EXIT_UNKNOWN_MUTATION) from exc

    staged_list = [str(p) for p in staged_paths]
    store.upsert_operation(op_id, {"reconcile_job_id": rec_job_id, "reconcile_staged_files": staged_list, "original_could_run": could_run})
    return fetch_pending_reconcile_job(rec_job_id=rec_job_id, op_record={**op_record, "reconcile_staged_files": staged_list, "original_could_run": could_run}, cfg=cfg, store=store, key=key, original_could_run=could_run)
