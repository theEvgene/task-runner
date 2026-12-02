"""Local execution and cross-host resume helpers for t-gitlab CLI."""
from __future__ import annotations
import argparse
import base64
import json
import time
from pathlib import Path
from typing import Any
from .bridge_runner import (
    MUTATING_COMMANDS,
    fetch_and_reconcile_job,
    fetch_pending_reconcile_job,
    mask_in_flight_unknown,
    reconcile_via_bridge,
)
from .bridge_stage import _cleanup_staged_files, bridge_cfg_from_args, resolve_shared_dell_dir
from .apply_commit import resume_commit
from .core_ci import prewrite_snapshot_job_retry, read_job_log, read_overview, retry_job
from .status_monitor import monitor_status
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
    completed_result,
    StateStore,
    compute_op_request_digest,
    operation_matches_request,
)
def resolve_mode(args: argparse.Namespace) -> str:
    if args.mode != "auto":
        return args.mode
    return "bridge"
def load_remote_reconcile_record(args: argparse.Namespace) -> dict[str, Any] | None:
    rec_file = getattr(args, "reconcile_file", None)
    rec_b64 = getattr(args, "reconcile_b64", None)
    raw_text: str | None = None
    if rec_file:
        p = Path(str(rec_file))
        if not p.is_file():
            raise TGitlabError("reconcile_file_missing", f"Reconcile snapshot not found: {rec_file}", exit_code=EXIT_INVALID)
        try:
            raw_text = p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise TGitlabError("reconcile_file_unreadable", f"Cannot read reconcile snapshot {rec_file}: {exc}", exit_code=EXIT_INVALID) from exc
    elif rec_b64:
        try:
            raw_text = base64.urlsafe_b64decode(str(rec_b64).encode("ascii")).decode("utf-8")
        except Exception as exc:
            raise TGitlabError("reconcile_payload_invalid", f"Invalid --reconcile-b64 payload: {exc}", exit_code=EXIT_INVALID) from exc
    if raw_text is None:
        return None
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise TGitlabError("reconcile_payload_invalid", f"Malformed reconcile snapshot JSON: {exc}", exit_code=EXIT_INVALID) from exc
    if not isinstance(parsed, dict) or not parsed.get("command"):
        raise TGitlabError("reconcile_payload_invalid", "Reconcile snapshot must be a JSON object with command", exit_code=EXIT_INVALID)
    return parsed
def _run_read_command(
    command: str,
    params: dict[str, Any],
    client: GitLabClient,
    chunk_dir: str | None,
    op_id: str,
) -> tuple[dict[str, Any], int]:
    if command == "source-identity":
        return source_identity(client, params["url"])
    if command == "overview":
        return read_overview(client, mr_url=params["url"], chunk_dir=chunk_dir, handle_prefix=op_id)
    if command == "pipeline-verify":
        def observe_gate():
            result, code = pipeline_verify(
            client,
            mr_url=params["url"],
            expected_sha=params["expected_sha"],
            profile_file=params.get("profile_file"),
            profile_sha256=params.get("profile_sha256"),
            plan_only=bool(params.get("plan")),
            )
            verdict = result.get("verdict")
            state = "running" if verdict == "pending" else "drift" if verdict == "mismatch" else "unavailable" if verdict == "unavailable" else "terminal"
            return {"verdict": state, "result": result, "code": code}
        if params.get("plan") or params.get("max_polls", 1) == 1:
            observation = observe_gate()
        else:
            count = 0
            def paced():
                nonlocal count
                if count:
                    time.sleep(params.get("interval_seconds", 5))
                count += 1
                return observe_gate()
            observation = monitor_status(paced, params["max_polls"])
        return observation["result"], observation["code"]
    if command == "diff":
        return read_diff(client, mr_url=params["url"], chunk_dir=chunk_dir, handle_prefix=op_id)
    if command == "discussions":
        return read_discussions(
            client,
            mr_url=params["url"],
            unresolved_only=params["unresolved"],
            include_system=params["include_system"],
            chunk_dir=chunk_dir,
            handle_prefix=op_id,
        )
    return read_job_log(
        client,
        job_id=params["job_id"],
        mr_url=params.get("url"),
        host=params.get("host"),
        project=params.get("project"),
        expected_sha=params.get("expected_sha"),
        chunk_dir=chunk_dir,
        handle_prefix=op_id,
    )
def execute_local(
    command: str,
    params: dict[str, Any],
    client: GitLabClient,
    args: argparse.Namespace,
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    chunk_dir = args.chunk_dir
    digest = compute_op_request_digest(command, params)
    explicit_op = bool(getattr(args, "op_id", None))
    if command in ("overview", "diff", "discussions", "job-log", "pipeline-verify", "source-identity"):
        if explicit_op:
            with store.operation_lock(op_id):
                existing = store.get_operation(op_id)
                if existing and not operation_matches_request(existing, command, params):
                    raise TGitlabError(
                        "op_id_request_mismatch",
                        f"--op-id {op_id} is already bound to a different request payload",
                        exit_code=EXIT_INVALID,
                        hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                    )
        res, code = _run_read_command(command, params, client, chunk_dir, op_id)
        if explicit_op:
            def _save_read(cur: dict[str, Any] | None) -> dict[str, Any]:
                if cur and not operation_matches_request(cur, command, params):
                    raise TGitlabError(
                        "op_id_request_mismatch",
                        f"--op-id {op_id} is already bound to a different request payload",
                        exit_code=EXIT_INVALID,
                        hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                    )
                return {
                    **(cur or {}),
                    "command": command,
                    "mode": mode,
                    "params": params,
                    "request_digest": digest,
                    "status": "completed" if code == EXIT_OK else "blocked",
                    "target": params.get("url") or params.get("project") or "",
                }
            store.transition(op_id, _save_read)
        return res, code
    plan_only = bool(params.get("plan"))
    if plan_only:
        return _mutate(command, params, client, op_id, {}, plan_only=True)
    with store.operation_lock(op_id):
        existing = store.get_operation(op_id)
        if existing:
            if not operation_matches_request(existing, command, params):
                raise TGitlabError(
                    "op_id_request_mismatch",
                    f"--op-id {op_id} is already bound to a different request payload",
                    exit_code=EXIT_INVALID,
                    hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                )
            if existing.get("status") == "completed" and isinstance(existing.get("result"), dict):
                return {**completed_result(existing), "reconciled": True}, EXIT_OK
            if existing.get("status") == "failed":
                term = existing.get("terminal_outcome") or existing.get("error_code") or "failed"
                raise TGitlabError(
                    "op_id_terminal_failure",
                    f"--op-id {op_id} reached terminal state ({term}); use `t-gitlab resume --op-id {op_id}` or a fresh --op-id",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    details={"op_id": op_id, "terminal_outcome": term},
                )
            if existing.get("status") in ("unknown", "in_progress"):
                rec_res, rec_code = reconcile_mutation_readback(client, existing)
                if rec_code == EXIT_OK:
                    store.upsert_operation(op_id, {"status": "completed", "original_could_run": False, "result": rec_res})
                elif rec_res.get("applied") is False and existing.get("original_could_run"):
                    rec_res = mask_in_flight_unknown(op_id, command, rec_res)
                return rec_res, rec_code
        pre: dict[str, Any] = {}
        if command == "reply":
            pre = prewrite_snapshot_reply(client, mr_url=params["url"], discussion_id=params["discussion_id"])
        elif command == "comment-line":
            pre = prewrite_snapshot_comment_line(client, mr_url=params["url"])
        elif command == "append-image":
            pre = prewrite_snapshot_append_image(client, mr_url=params["url"])
        elif command == "rebase":
            pre = prewrite_snapshot_rebase(client, mr_url=params["url"])
        elif command == "job-retry":
            pre = prewrite_snapshot_job_retry(
                client,
                job_id=params["job_id"],
                mr_url=params.get("url"),
                host=params.get("host"),
                project=params.get("project"),
            )
        store.upsert_operation(
            op_id,
            {
                "command": command,
                "mode": mode,
                "params": params,
                "request_digest": digest,
                "pre_write": pre,
                "status": "in_progress",
                "target": params.get("url") or params.get("project") or "",
            },
        )
        def _uploaded(upload_meta: dict[str, Any]) -> None:
            pre.update(upload_meta)
            store.upsert_operation(op_id, {"pre_write": pre})
        def _sent(new_jid: int) -> None:
            pre["new_job_id"] = int(new_jid)
            store.upsert_operation(op_id, {"pre_write": pre})
        def _before(snapshot: dict[str, Any]) -> None:
            pre.update(snapshot)
            store.upsert_operation(op_id, {"pre_write": pre})
        res, code = _mutate(
            command,
            params,
            client,
            op_id,
            pre,
            plan_only=False,
            on_uploaded=_uploaded,
            on_sent=_sent,
            on_before=_before,
        )
        if pre and command in ("rebase", "append-image", "job-retry"):
            store.upsert_operation(op_id, {"pre_write": pre})
        next_status = (
            "completed"
            if code == EXIT_OK
            else ("unknown" if code in (EXIT_UNKNOWN_MUTATION, EXIT_UNKNOWN) else "blocked")
        )
        store.upsert_operation(op_id, {"status": next_status, "result": res})
        return res, code
def _mutate(
    command: str,
    params: dict[str, Any],
    client: GitLabClient,
    op_id: str,
    pre: dict[str, Any],
    *,
    plan_only: bool,
    on_uploaded: Any | None = None,
    on_sent: Any | None = None,
    on_before: Any | None = None,
) -> tuple[dict[str, Any], int]:
    if command == "reply":
        return reply_discussion(
            client, mr_url=params["url"], discussion_id=params["discussion_id"],
            body=params["body"], allow_resolved=params["allow_resolved"], plan_only=plan_only,
        )
    if command == "resolve":
        return resolve_discussion(
            client, mr_url=params["url"], discussion_id=params["discussion_id"], resolved=params["resolved"], plan_only=plan_only
        )
    if command == "comment-line":
        return comment_line(
            client,
            mr_url=params["url"],
            path=params.get("path"),
            new_line=params.get("new_line"),
            expected_sha=params.get("expected_sha"),
            position=params.get("position"),
            body=params["body"],
            plan_only=plan_only,
            on_before_post=on_before,
        )
    if command == "create-mr":
        return create_mr(
            client, host=params["host"], project=params["project"], source_branch=params["source_branch"],
            expected_sha=params["expected_sha"], title=params["title"], description=requested_description(params),
            target_branch=params["target_branch"], draft=params["draft"], plan_only=plan_only,
        )
    if command == "set-draft":
        return set_draft(client, mr_url=params["url"], draft=params["draft"], plan_only=plan_only)
    if command == "close-mr":
        return close_mr(client, mr_url=params["url"], plan_only=plan_only)
    if command == "append-image":
        return append_image(
            client, mr_url=params["url"], image_file=params["image_file"], alt=params.get("alt"), plan_only=plan_only, on_uploaded=on_uploaded
        )
    if command == "approve":
        return approve_mr(client, mr_url=params["url"], expected_sha=params["expected_sha"], plan_only=plan_only)
    if command == "job-retry":
        return retry_job(
            client, job_id=params["job_id"], mr_url=params.get("url"),
            host=params.get("host"), project=params.get("project"), plan_only=plan_only, on_submitted=on_sent,
            on_before_post=on_before,
        )
    if command == "rebase":
        return rebase_mr(
            client, mr_url=params["url"], expected_sha=params.get("expected_sha"),
            plan_only=plan_only, pre_write=pre if not plan_only else None, op_id=op_id,
        )
    raise TGitlabError("unknown_command", f"Unsupported command: {command}", exit_code=EXIT_INVALID)
def execute_resume(
    *,
    op_id: str,
    args: argparse.Namespace,
    store: StateStore,
    active_client: GitLabClient,
    client_override: GitLabClient | None,
    mode: str = "lenovo-local",
) -> tuple[dict[str, Any], int, str | None]:
    """Execute `t-gitlab resume` locally or over the signed bridge without duplicate writes."""
    remote_snap = load_remote_reconcile_record(args)
    if remote_snap is not None:
        if mode == "bridge" and client_override is None:
            bridge_cfg_from_args(args)
            raise TGitlabError(
                "local_execution_disallowed",
                "Refusing local GitLab readback in bridge mode without --mode lenovo-local",
                exit_code=EXIT_INVALID,
                hint="Run --reconcile-file/--reconcile-b64 on Lenovo with --mode lenovo-local",
            )
        local_rec = store.get_operation(op_id) or {}
        merged_pre = {**(remote_snap.get("pre_write") or {}), **(local_rec.get("pre_write") or {})}
        merged = {**remote_snap, "op_id": op_id, "pre_write": merged_pre}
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
    if rec.get("status") == "completed" and isinstance(rec.get("result"), dict):
        return {**completed_result(rec), "resumed": True}, EXIT_OK, rec.get("job_id")
    if rec.get("command") == "apply-commit":
        return resume_commit(rec, bridge_cfg_from_args(args), store, op_id, mode)
    if rec.get("mode") == "bridge" and client_override is None:
        cfg = bridge_cfg_from_args(args)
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
                if exit_code == EXIT_UNKNOWN_MUTATION and rec.get("command") in MUTATING_COMMANDS:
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
        bridge_cfg_from_args(args)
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
    elif result_payload.get("applied") is False:
        could_run = bool(
            rec.get("original_could_run")
            or (rec.get("mode") == "bridge" and rec.get("status") in ("submitting", "submitted", "unknown") and not rec.get("job_id"))
        )
        if could_run:
            result_payload = mask_in_flight_unknown(op_id, str(rec.get("command") or ""), result_payload)
            store.upsert_operation(op_id, {"status": "unknown", "original_could_run": True, "error_code": "mutation_outcome_unknown"})
    return result_payload, exit_code, rec.get("job_id")
