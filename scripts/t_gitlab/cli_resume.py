"""Local execution and cross-host resume helpers for t-gitlab CLI."""
from __future__ import annotations
import argparse
import base64
import json
from pathlib import Path
from typing import Any
from .bridge_runner import (
    MUTATING_COMMANDS,
    fetch_and_reconcile_job,
    fetch_pending_reconcile_job,
    mask_in_flight_unknown,
    reconcile_via_bridge,
)
from .bridge_route import named_config, public_result
from .bridge_stage import _cleanup_staged_files, bridge_cfg_from_args, resolve_shared_dell_dir
from .apply_commit import resume_commit
from .auto_reconcile import reconcile_auto_merge
from .core_ci import prewrite_snapshot_job_retry, read_job_log, read_overview, retry_job
from .core_gate import pipeline_verify
from .core_source_identity import source_identity
from .core_mr import append_image, close_mr, create_mr, prewrite_snapshot_append_image, requested_description, set_draft
from .core_read import read_diff, read_discussions
from .core_rebase import prewrite_snapshot_rebase, rebase_mr
from .core_reconcile import reconcile_mutation_readback
from .core_write import (
    approve_mr,
    comment_line,
    prewrite_snapshot_comment_line,
    prewrite_snapshot_reply,
    reply_discussion,
    resolve_discussion,
)
from .gitlab_client import GitLabClient
from .models import (
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
)
from .state import (
    cached_discussion_read,
    completed_result,
    StateStore,
    compute_op_request_digest,
    operation_matches_request,
)
from .cli_exec import load_remote_reconcile_record
def _execute_resume(
    *,
    op_id: str,
    args: argparse.Namespace,
    store: StateStore,
    active_client: GitLabClient,
    client_override: GitLabClient | None,
    mode: str = "lenovo-local",
) -> tuple[dict[str, Any], int, str | None]:
    """Execute `t-gitlab resume` locally or over the signed bridge without duplicate writes."""
    named_cfg = named_config(args, store.get_operation(op_id), mode=mode, client_override=client_override)
    remote_snap = load_remote_reconcile_record(args)
    if remote_snap is not None:
        if mode == "bridge" and client_override is None:
            (named_cfg or bridge_cfg_from_args(args))
            raise TGitlabError(
                "local_execution_disallowed",
                "Refusing local GitLab readback in bridge mode without --mode lenovo-local",
                exit_code=EXIT_INVALID,
                hint="Run --reconcile-file/--reconcile-b64 on Lenovo with --mode lenovo-local",
            )
        local_rec = store.get_operation(op_id) or {}
        command = remote_snap["command"]
        params = remote_snap.get("params", {})
        remote_pre = remote_snap.get("pre_write", {})
        local_pre = local_rec.get("pre_write", {})
        if not isinstance(command, str) or not all(isinstance(value, dict) for value in (params, remote_pre, local_pre)):
            raise TGitlabError("reconcile_payload_invalid", "Invalid command, parameters or pre-write snapshot", exit_code=EXIT_INVALID)
        if (remote_snap.get("op_id", op_id) != op_id or
            (local_rec and not operation_matches_request(local_rec, command, params)) or
            (remote_snap.get("request_digest") and not operation_matches_request(remote_snap, command, params))):
            raise TGitlabError("reply_identity_unconfirmed", "Staged snapshot identifies a different operation or request", exit_code=EXIT_INVALID)
        if local_rec.get("status") == "completed":
            try:
                return {**completed_result(local_rec), "resumed": True}, EXIT_OK, local_rec.get("job_id")
            except TGitlabError as exc:
                if exc.code != "reply_identity_unconfirmed":
                    raise
        merged_pre = {**remote_pre, **local_pre}
        merged = {k: v for k, v in remote_snap.items() if k != "result"}
        merged.update({"op_id": op_id, "pre_write": merged_pre})
        local_result = local_rec.get("result")
        if isinstance(local_result, dict):
            merged["result"] = local_result
        result_payload, exit_code = reconcile_mutation_readback(active_client, merged)
        if exit_code == EXIT_OK:
            result_payload["resumed"] = True
            store.upsert_operation(
                op_id,
                {"command": merged["command"], "params": merged.get("params") or {}, "pre_write": merged_pre, "status": "completed", "result": result_payload},
            )
        return result_payload, exit_code, None
    rec = store.get_operation(op_id)
    if rec is None:
        raise TGitlabError("op_not_found", f"No saved operation for --op-id {op_id}", exit_code=EXIT_INVALID)
    if rec.get("command") == "ci-wait" and rec.get("ci_monitor") is not None:
        if client_override is not None or mode != "bridge":
            raise TGitlabError("local_execution_disallowed", "Resume the original signed CI monitor in bridge mode", exit_code=EXIT_INVALID)
        from .bridge_runner import execute_via_bridge
        result, code = execute_via_bridge(command="ci-wait", params=rec["params"],
                                          cfg=named_cfg or bridge_cfg_from_args(args), store=store, op_id=op_id)
        return {**result, "resumed": True}, code, result.get("job_id")
    if rec.get("command") == "job-artifacts" and rec.get("mode") == "bridge" and rec.get("status") == "completed":
        if client_override is not None or mode != "bridge":
            raise TGitlabError("local_execution_disallowed", "Resume the original signed artifact export in bridge mode", exit_code=EXIT_INVALID)
        from .bridge_runner import execute_via_bridge
        result, code = execute_via_bridge(command="job-artifacts", params=rec["params"],
                                          cfg=named_cfg or bridge_cfg_from_args(args), store=store, op_id=op_id)
        return result, code, rec.get("job_id")
    cached = cached_discussion_read(rec)
    if cached is not None:
        return *cached, rec.get("job_id")
    if rec.get("status") == "completed" and (rec.get("command") == "reply" or isinstance(rec.get("result"), dict)):
        try:
            return {**completed_result(rec), "resumed": True}, EXIT_OK, rec.get("job_id")
        except TGitlabError as exc:
            if exc.code != "reply_identity_unconfirmed":
                raise
            rec = {**rec, "status": "unknown"}
            if rec.get("mode") == "bridge":
                result_payload, exit_code = reconcile_via_bridge(op_record=rec, cfg=(named_cfg or bridge_cfg_from_args(args)), store=store, original_could_run=False)
                return result_payload, exit_code, rec.get("job_id")
    if rec.get("command") == "apply-commit":
        return resume_commit(rec, (named_cfg or bridge_cfg_from_args(args)), store, op_id, mode)
    if rec.get("command") == "auto-merge" and rec.get("mode") != "bridge":
        # Lenovo-local control outcomes have no readback: reconcile without
        # reissuing any control call. Bridge-mode records keep the generic
        # queue resume flow below untouched.
        result_payload, exit_code = reconcile_auto_merge(rec, op_id=op_id)
        return result_payload, exit_code, rec.get("job_id")
    if rec.get("mode") == "bridge" and client_override is None:
        cfg = (named_cfg or bridge_cfg_from_args(args))
        queue_dir = Path(str(cfg["queue_dir"]))
        job_id_logged: str | None = str(rec["job_id"]) if rec.get("job_id") else None
        def _reconcile_after_bridge(*, original_could_run: bool = False) -> tuple[dict[str, Any], int]:
            return reconcile_via_bridge(op_record=rec, cfg=cfg, store=store, original_could_run=original_could_run)
        pending_rec_id = str(rec.get("reconcile_job_id") or "").strip()
        if pending_rec_id and rec.get("command") in MUTATING_COMMANDS:
            could_run = (job_id_logged is None) or bool(rec.get("original_could_run"))
            try:
                result_payload, exit_code = fetch_pending_reconcile_job(
                    rec_job_id=pending_rec_id,
                    op_record=rec,
                    cfg=cfg,
                    store=store,
                    original_could_run=could_run,
                )
                return result_payload, exit_code, pending_rec_id
            except TGitlabError as rec_err:
                lan_status = (rec_err.details or {}).get("lan_job_status") or {}
                outcome = lan_status.get("outcome")
                proof = lan_status.get("proof") or {}
                job_absent = proof.get("job") == "absent" and proof.get("result") == "absent"
                should_resubmit_rec = (
                    rec_err.code in ("bridge_job_timed_out", "bridge_empty_stdout", "bridge_invalid_receipt", "bridge_output_truncated")
                    or (rec_err.code == "bridge_reconcile_timeout" and outcome == "unknown" and job_absent)
                )
                if not should_resubmit_rec:
                    raise
                if rec.get("reconcile_staged_files"):
                    _cleanup_staged_files(rec.get("reconcile_staged_files"))
                store.upsert_operation(op_id, {"reconcile_job_id": None, "reconcile_staged_files": []})
                rec = store.get_operation(op_id) or rec
                result_payload, exit_code = _reconcile_after_bridge(original_could_run=could_run)
                return result_payload, exit_code, str(result_payload.get("reconcile_job_id") or pending_rec_id)
        dead_terminal = rec.get("status") == "failed" and rec.get("terminal_outcome") in (
            "worker_timeout", "truncated", "worker_failure", "unknown_status"
        )
        unpublished_pre_submit = bool(
            job_id_logged
            and rec.get("status") in ("submitting", "submit_failed")
            and not (queue_dir / "jobs" / f"{job_id_logged}.json").is_file()
            and not (queue_dir / "results" / f"{job_id_logged}.json").is_file()
        )
        if job_id_logged and not dead_terminal and not unpublished_pre_submit:
            try:
                result_payload, exit_code = fetch_and_reconcile_job(job_id=job_id_logged, op_id=op_id, cfg=cfg, store=store)
                result_payload["resumed"] = True
                error = result_payload.get("error")
                refused_identity = isinstance(error, dict) and error.get("code") == "reply_identity_unconfirmed"
                if exit_code == EXIT_UNKNOWN_MUTATION and rec.get("command") in MUTATING_COMMANDS and not refused_identity:
                    result_payload, exit_code = _reconcile_after_bridge(original_could_run=False)
            except TGitlabError as fetch_err:
                lan_status = (fetch_err.details or {}).get("lan_job_status") or {}
                outcome = lan_status.get("outcome")
                proof = lan_status.get("proof") or {}
                job_absent = proof.get("job") == "absent" and proof.get("result") == "absent"
                should_reconcile = rec.get("command") in MUTATING_COMMANDS and (
                    fetch_err.code in ("bridge_job_timed_out", "bridge_empty_stdout", "bridge_invalid_receipt", "bridge_output_truncated")
                    or (fetch_err.code == "bridge_fetch_timeout" and outcome == "unknown" and job_absent)
                )
                if not should_reconcile:
                    raise
                result_payload, exit_code = _reconcile_after_bridge(original_could_run=False)
                job_id_logged = str(result_payload.get("reconcile_job_id") or job_id_logged)
        elif rec.get("command") in MUTATING_COMMANDS:
            could_run = (job_id_logged is None) or bool(rec.get("original_could_run"))
            if unpublished_pre_submit:
                could_run = bool(rec.get("original_could_run"))
            result_payload, exit_code = _reconcile_after_bridge(original_could_run=could_run)
            job_id_logged = str(result_payload.get("reconcile_job_id") or rec.get("job_id") or "") or None
        else:
            raise TGitlabError(
                "reconcile_unsupported",
                f"Cannot reconcile non-mutating command {rec.get('command')!r} without job result",
                exit_code=EXIT_UNKNOWN_MUTATION,
            )
        return result_payload, exit_code, job_id_logged
    if mode == "bridge" and client_override is None:
        (named_cfg or bridge_cfg_from_args(args))
        raise TGitlabError(
            "local_execution_disallowed",
            "Refusing local GitLab readback in bridge mode without --mode lenovo-local",
            exit_code=EXIT_INVALID,
            hint="Run on Lenovo with --mode lenovo-local",
        )
    result_payload, exit_code = reconcile_mutation_readback(active_client, rec)
    if exit_code == EXIT_OK:
        result_payload["resumed"] = True
        store.upsert_operation(op_id, {"status": "completed", "original_could_run": False, "result": result_payload})
    elif exit_code == EXIT_UNKNOWN_MUTATION and result_payload.get("applied") is not True:
        could_run = bool(
            rec.get("original_could_run")
            or (rec.get("mode") == "bridge" and rec.get("status") in ("submitting", "submitted", "unknown") and not rec.get("job_id"))
        )
        if could_run:
            result_payload = mask_in_flight_unknown(op_id, str(rec.get("command") or ""), result_payload)
            store.upsert_operation(op_id, {"status": "unknown", "original_could_run": True, "error_code": "mutation_outcome_unknown"})
    return result_payload, exit_code, rec.get("job_id")


def execute_resume(*, op_id, args, store, active_client, client_override, mode="lenovo-local"):
    # Serialize fetch/reconcile selection so concurrent resumes retain one job.
    with store.operation_lock(op_id):
        result, code, job_id = _execute_resume(op_id=op_id, args=args, store=store,
            active_client=active_client, client_override=client_override, mode=mode)
        route = (store.get_operation(op_id) or {}).get("bridge_route") or {}
        return public_result(result, {"bridge_target": route.get("target")}), code, job_id
