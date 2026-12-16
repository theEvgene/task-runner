"""Local execution and cross-host resume helpers for t-gitlab CLI."""
from __future__ import annotations
import argparse
import base64
from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any
from . import SCHEMA_VERSION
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
from .core_ci_wait import wait_for_pipeline
from .status_monitor import monitor_gate
from .core_gate import pipeline_verify
from .core_source_identity import source_identity
from .core_mr import append_image, close_mr, create_mr, prewrite_snapshot_append_image, requested_description, set_draft
from .core_merge import MERGE_ATTEMPT_PHASE, merge_mr, prewrite_snapshot_merge
from .core_read import read_diff, read_discussions
from .core_rebase import prewrite_snapshot_rebase, rebase_mr
from .core_reconcile import reconcile_mutation_readback
from .core_summary import summarize_mrs
from .core_write import (
    approve_mr,
    comment_line,
    prewrite_snapshot_comment_line,
    prewrite_snapshot_reply,
    reply_discussion,
    resolve_discussion,
)
from .gitlab_client import GitLabClient
from . import auto_lock as _auto_lock
from .models import (
    EXIT_BLOCKED,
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
    if command == "remediation-overview":
        from .remediation_read import remediation_overview
        return remediation_overview(client, mr_url=params["url"], expected_sha=params["expected_sha"],
                                    profile_file=params["profile_file"], profile_sha256=params["profile_sha256"])
    if command == "source-identity":
        if params.get("pair_state"):
            from .pair_state import pair_state
            return pair_state(client, params["url"])
        return source_identity(client, params["url"])
    if command == "overview":
        return read_overview(client, mr_url=params["url"], chunk_dir=chunk_dir, handle_prefix=op_id)
    if command == "mr-summary":
        return summarize_mrs(
            client,
            mr_urls=params["url"],
            chunk_dir=chunk_dir,
            handle_prefix=op_id,
            profile_file=params.get("profile_file"),
            profile_sha256=params.get("profile_sha256"),
            max_mrs=params.get("max_mrs", 20),
        )
    if command == "job-artifacts":
        from .job_artifacts import export_job_artifacts
        return export_job_artifacts(client, mr_url=params["url"], expected_sha=params["expected_sha"],
                                    job_id=params["job_id"], chunk_dir=chunk_dir)
    if command == "ci-wait":
        return wait_for_pipeline(
            client,
            mr_url=params["url"],
            expected_sha=params["expected_sha"],
            max_polls=params.get("max_polls", 1),
            interval_seconds=params.get("interval_seconds", 10),
        )
    if command == "pipeline-verify":
        return monitor_gate(
            lambda: pipeline_verify(
                client, mr_url=params["url"], expected_sha=params["expected_sha"],
                profile_file=params.get("profile_file"), profile_sha256=params.get("profile_sha256"),
                plan_only=bool(params.get("plan")),
            ),
            1 if params.get("plan") else params.get("max_polls", 1),
            params.get("interval_seconds", 5),
        )
    if command == "diff":
        return read_diff(client, mr_url=params["url"], chunk_dir=chunk_dir, handle_prefix=op_id)
    if command == "discussions":
        return read_discussions(
            client,
            mr_url=params["url"],
            unresolved_only=params["unresolved"],
            discussion_id=params.get("discussion_id"),
            note_id=params.get("note_id"),
            include_system=params["include_system"],
            include_non_resolvable=params.get("include_non_resolvable", False),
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
        attempt_summary=params.get("attempt_summary", False),
        chunk_dir=chunk_dir,
        handle_prefix=op_id,
    )
def _execute_auto_merge(
    command: str,
    params: dict[str, Any],
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    """Run one local Lenovo control(action, params) call with op-id idempotency."""
    action = str(params.get("action") or "")
    control_params = {key: value for key, value in params.items() if key != "action"}
    digest = compute_op_request_digest(command, params)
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
            saved = existing.get("result")
            if isinstance(saved, dict):
                saved_code = existing.get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = (existing.get("result_summary") or {}).get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = saved.get("exit_code")
                if isinstance(saved_code, bool) or not isinstance(saved_code, int):
                    saved_code = EXIT_OK if existing.get("status") == "completed" else 1
                out = dict(saved)
                if existing.get("status") == "completed":
                    out["reconciled"] = True
                return out, saved_code
            if existing.get("status") in ("in_progress", "submitting", "unknown"):
                raise TGitlabError(
                    "auto_merge_recovery_required",
                    f"--op-id {op_id} auto-merge outcome is not confirmed; refusing a duplicate control call",
                    exit_code=EXIT_UNKNOWN,
                    hint=f"Run `t-gitlab status --op-id {op_id}`; the runtime owns idempotent recovery",
                )
            raise TGitlabError(
                "op_id_terminal_failure",
                f"--op-id {op_id} reached terminal state; use a fresh --op-id",
                exit_code=EXIT_UNKNOWN_MUTATION,
            )
        store.upsert_operation(
            op_id,
            {
                "command": command,
                "mode": mode,
                "params": params,
                "request_digest": digest,
                "status": "in_progress",
                "target": params.get("url") or params.get("host") or "",
            },
        )
        from . import auto_runtime
        raw, raw_code = auto_runtime.control(action, control_params)
        code = int(raw_code)
        out = dict(raw) if isinstance(raw, dict) else {"value": raw}
        out.setdefault("schema", SCHEMA_VERSION)
        out.setdefault("command", "auto-merge")
        out.setdefault("action", action)
        out.setdefault("ok", code == EXIT_OK)
        next_status = "completed" if code == EXIT_OK else ("unknown" if code in (EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION) else "blocked")
        store.upsert_operation(
            op_id,
            {
                "status": next_status,
                "exit_code": code,
                "result": out,
                "result_summary": {"ok": out.get("ok"), "exit_code": code},
                "original_could_run": False if code == EXIT_OK else True,
            },
        )
        return out, code


def execute_local(
    command: str,
    params: dict[str, Any],
    client: GitLabClient,
    args: argparse.Namespace,
    store: StateStore,
    op_id: str,
    mode: str,
) -> tuple[dict[str, Any], int]:
    from .bridge_route import has_named_route
    if not params.get("plan") and has_named_route(store.get_operation(op_id)):
        raise TGitlabError("target_requires_bridge", "Named operation cannot use local GitLab execution", exit_code=EXIT_INVALID)
    if command == "auto-merge":
        return _execute_auto_merge(command, params, store, op_id, mode)
    chunk_dir = args.chunk_dir
    digest = compute_op_request_digest(command, params)
    explicit_op = bool(getattr(args, "op_id", None))
    if command in ("overview", "diff", "discussions", "job-log", "job-artifacts", "pipeline-verify", "source-identity", "mr-summary", "ci-wait", "remediation-overview"):
        exact = command == "discussions" and (params.get("discussion_id") or params.get("note_id"))
        with store.operation_lock(op_id) if exact else nullcontext():
            if explicit_op or exact:
                existing = store.get_operation(op_id)
                if existing and not operation_matches_request(existing, command, params):
                    raise TGitlabError(
                        "op_id_request_mismatch",
                        f"--op-id {op_id} is already bound to a different request payload",
                        exit_code=EXIT_INVALID,
                        hint="Use a fresh --op-id or run `t-gitlab resume --op-id <id>`",
                    )
                cached = cached_discussion_read(existing or {})
                if cached is not None:
                    return cached
            res, code = _run_read_command(command, params, client, chunk_dir, op_id)
            if explicit_op or exact:
                def _save_read(cur: dict[str, Any] | None) -> dict[str, Any]:
                    if cur and not operation_matches_request(cur, command, params):
                        raise TGitlabError("op_id_request_mismatch", f"--op-id {op_id} is already bound to a different request payload", exit_code=EXIT_INVALID)
                    return {
                        **(cur or {}), "command": command, "mode": mode, "params": params,
                        "request_digest": digest, "status": "completed" if code == EXIT_OK else "blocked",
                        "target": params.get("url") or params.get("project") or "",
                        **({"result": res, "result_summary": {"exit_code": code}} if exact else {}),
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
            if existing.get("status") == "completed" and (command == "reply" or isinstance(existing.get("result"), dict)):
                try:
                    return {**completed_result(existing), "reconciled": True}, EXIT_OK
                except TGitlabError as exc:
                    if exc.code != "reply_identity_unconfirmed":
                        raise
                    existing = {**existing, "status": "unknown"}
            if existing.get("status") == "failed":
                term = existing.get("terminal_outcome") or existing.get("error_code") or "failed"
                raise TGitlabError(
                    "op_id_terminal_failure",
                    f"--op-id {op_id} reached terminal state ({term}); use `t-gitlab resume --op-id {op_id}` or a fresh --op-id",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    details={"op_id": op_id, "terminal_outcome": term},
                )
            if existing.get("status") in ("unknown", "in_progress") or (
                command == "merge-mr"
                and existing.get("status") == "blocked"
                and (existing.get("pre_write") or {}).get("mutation_phase") == MERGE_ATTEMPT_PHASE
            ):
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
        elif command == "merge-mr":
            pre = prewrite_snapshot_merge(client, mr_url=params["url"])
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
            if command == "reply" and "existing_note_ids" in snapshot:
                snapshot["existing_note_ids"] = sorted(set(pre.get("existing_note_ids", [])) | set(snapshot["existing_note_ids"]))
            pre.update(snapshot)
            store.upsert_operation(op_id, {"pre_write": pre})
        try:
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
        except TGitlabError as error:
            if params.get("require_approval") and command in ("resolve", "job-retry"):
                attempted = pre.get("mutation_phase") == "put_attempted" or pre.get("post_attempted") is True
                error.details["mutation_attempted"] = attempted
                if attempted:
                    error.exit_code = EXIT_UNKNOWN_MUTATION
            raise
        if pre and command in ("rebase", "append-image", "job-retry"):
            store.upsert_operation(op_id, {"pre_write": pre})
        next_status = (
            "completed"
            if code == EXIT_OK
            else ("unknown" if code in (EXIT_UNKNOWN_MUTATION, EXIT_UNKNOWN) else "blocked")
        )
        store.upsert_operation(op_id, {"status": next_status, "result": res})
        return res, code
_MR_WRITE_COMMANDS = frozenset(
    {
        "reply",
        "resolve",
        "comment-line",
        "set-draft",
        "close-mr",
        "append-image",
        "approve",
        "rebase",
        "merge-mr",
    }
)


def mr_lock(url: str, manual: bool = False):
    """Indirection over auto_lock.mr_lock so callers/tests can observe locking."""
    return _auto_lock.mr_lock(url, manual=manual)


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
    url = params.get("url")
    if (
        not plan_only
        and command in _MR_WRITE_COMMANDS
        and isinstance(url, str)
        and url.strip()
    ):
        with mr_lock(url, manual=True) as locked:
            if not locked:
                raise TGitlabError(
                    "mr_lock_unavailable",
                    f"Could not acquire the manual MR lock for {url}",
                    exit_code=EXIT_BLOCKED,
                )
            return _mutate_unlocked(
                command, params, client, op_id, pre,
                plan_only=plan_only,
                on_uploaded=on_uploaded,
                on_sent=on_sent,
                on_before=on_before,
            )
    return _mutate_unlocked(
        command, params, client, op_id, pre,
        plan_only=plan_only,
        on_uploaded=on_uploaded,
        on_sent=on_sent,
        on_before=on_before,
    )


def _mutate_unlocked(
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
            body=params["body"], allow_resolved=params["allow_resolved"], plan_only=plan_only, on_before=on_before,
        )
    if command == "resolve":
        return resolve_discussion(
            client, mr_url=params["url"], discussion_id=params["discussion_id"], resolved=params["resolved"], plan_only=plan_only,
            require_approval=params.get("require_approval", False),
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
        return approve_mr(client, mr_url=params["url"], expected_sha=params["expected_sha"], plan_only=plan_only, on_before_post=on_before)
    if command == "job-retry":
        return retry_job(
            client, job_id=params["job_id"], mr_url=params.get("url"),
            host=params.get("host"), project=params.get("project"), plan_only=plan_only, on_submitted=on_sent,
            on_before_post=on_before, expected_head=params.get("expected_sha"),
            expected_pipeline_id=params.get("expected_pipeline_id"), require_approval=params.get("require_approval", False),
        )
    if command == "rebase":
        return rebase_mr(
            client, mr_url=params["url"], expected_sha=params.get("expected_sha"),
            plan_only=plan_only, pre_write=pre if not plan_only else None, op_id=op_id,
        )
    if command == "merge-mr":
        from .pair_merge_guard import pair_guard
        guard = pair_guard(client, params)
        result, code = merge_mr(
            client,
            mr_url=params["url"],
            expected_sha=params["expected_sha"],
            squash=params.get("squash", True),
            remove_source_branch=params.get("remove_source_branch", False),
            profile_file=params.get("profile_file"),
            profile_sha256=params.get("profile_sha256"),
            plan_only=plan_only,
            on_attempt=on_before,
            pre_submit=guard,
        )
        if plan_only and guard:
            result["guards"].append("explicit paired snapshot and fresh strict readiness")
            result["pair_state_sha256"] = params["pair_state_sha256"]
        return result, code
    raise TGitlabError("unknown_command", f"Unsupported command: {command}", exit_code=EXIT_INVALID)
from .cli_resume import execute_resume
