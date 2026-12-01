"""Offline CLI parameter extraction and validation."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .diff_parser import parse_inline_position_input
from .models import (
    EXIT_INVALID,
    TGitlabError,
    parse_mr_url,
    validate_branch,
    validate_host,
    validate_job_id,
    validate_op_id,
    validate_project_path,
    validate_sha,
)
from .spec import get_command_spec


def read_text_or_file(inline: str | None, file_path: str | None, label: str) -> str | None:
    if inline is not None and file_path is not None:
        raise TGitlabError("conflicting_text_options", f"Pass either --{label} or --{label}-file, not both", exit_code=EXIT_INVALID)
    if file_path is not None:
        p = Path(file_path)
        if not p.is_file():
            raise TGitlabError("file_not_found", f"--{label}-file not found: {file_path}", exit_code=EXIT_INVALID)
        return p.read_text(encoding="utf-8-sig")
    return inline


def extract_and_validate_params(command: str, args: argparse.Namespace) -> dict[str, Any]:
    if get_command_spec(command) is None:
        raise TGitlabError("unknown_command", f"Unknown command: {command}", exit_code=EXIT_INVALID)

    if command in ("overview", "diff", "close-mr"):
        return {"url": parse_mr_url(args.url or "")["url"], "plan": bool(args.plan)}

    if command == "discussions":
        return {"url": parse_mr_url(args.url or "")["url"], "unresolved": bool(args.unresolved), "include_system": bool(args.include_system)}

    if command == "reply":
        url = parse_mr_url(args.url or "")["url"]
        disc = (args.discussion_id or "").strip()
        if not disc:
            raise TGitlabError("missing_discussion_id", "--discussion-id is required for reply", exit_code=EXIT_INVALID)
        body = read_text_or_file(args.body, args.body_file, "body")
        if not (body or "").strip():
            raise TGitlabError("empty_body", "--body or --body-file with non-empty text is required", exit_code=EXIT_INVALID)
        return {"url": url, "discussion_id": disc, "body": body, "allow_resolved": bool(args.allow_resolved), "plan": bool(args.plan)}

    if command == "resolve":
        url = parse_mr_url(args.url or "")["url"]
        disc = (args.discussion_id or "").strip()
        if not disc:
            raise TGitlabError("missing_discussion_id", "--discussion-id is required for resolve", exit_code=EXIT_INVALID)
        if args.resolved and args.unresolve:
            raise TGitlabError("conflicting_flags", "Pass either --resolved or --unresolve, not both", exit_code=EXIT_INVALID)
        return {"url": url, "discussion_id": disc, "resolved": not bool(args.unresolve), "unresolve": bool(args.unresolve), "plan": bool(args.plan)}

    if command == "comment-line":
        url = parse_mr_url(args.url or "")["url"]
        body = read_text_or_file(args.body, args.body_file, "body")
        if not (body or "").strip():
            raise TGitlabError("empty_body", "--body or --body-file with non-empty text is required", exit_code=EXIT_INVALID)
        pos_inline = getattr(args, "position", None)
        pos_file = getattr(args, "position_file", None)
        has_pos = pos_inline is not None or pos_file is not None
        has_legacy = bool((args.path or "").strip()) or args.new_line is not None or bool((args.expected_sha or "").strip())
        if has_pos:
            if has_legacy:
                raise TGitlabError(
                    "conflicting_position_options",
                    "Pass either --position/--position-file or --path/--new-line/--expected-sha, not both",
                    exit_code=EXIT_INVALID,
                )
            pos_raw = read_text_or_file(pos_inline, pos_file, "position")
            pos_obj = parse_inline_position_input(pos_raw, mr_url=url)
            return {"url": url, "position": pos_obj, "body": body, "plan": bool(args.plan)}
        if not (args.path or "").strip():
            raise TGitlabError("missing_path", "--path or --position/--position-file is required for comment-line", exit_code=EXIT_INVALID)
        if args.new_line is None or args.new_line < 1:
            raise TGitlabError("invalid_new_line", "--new-line must be >= 1", exit_code=EXIT_INVALID)
        sha = validate_sha(args.expected_sha or "")
        return {"url": url, "path": args.path.strip(), "new_line": int(args.new_line), "expected_sha": sha, "body": body, "plan": bool(args.plan)}

    if command == "create-mr":
        host = validate_host(args.host or "")
        project = validate_project_path(args.project or "")
        src = validate_branch(args.source_branch or "", "--source-branch")
        sha = validate_sha(args.expected_sha or "")
        title = read_text_or_file(args.title, args.title_file, "title")
        if not (title or "").strip():
            raise TGitlabError("empty_title", "--title or --title-file is required", exit_code=EXIT_INVALID)
        desc = read_text_or_file(args.description, args.description_file, "description") or ""
        if args.draft and args.ready:
            raise TGitlabError("conflicting_flags", "Pass either --draft or --ready, not both", exit_code=EXIT_INVALID)
        tgt = validate_branch(args.target_branch, "--target-branch") if args.target_branch else None
        return {
            "host": host, "project": project, "source_branch": src, "target_branch": tgt,
            "expected_sha": sha, "title": title.strip(), "description": desc,
            "draft": bool(args.draft), "ready": not bool(args.draft), "plan": bool(args.plan),
        }

    if command == "set-draft":
        url = parse_mr_url(args.url or "")["url"]
        if args.draft == args.ready:
            raise TGitlabError("missing_draft_state", "Pass exactly one of --draft or --ready", exit_code=EXIT_INVALID)
        return {"url": url, "draft": bool(args.draft), "ready": bool(args.ready), "plan": bool(args.plan)}

    if command == "append-image":
        url = parse_mr_url(args.url or "")["url"]
        if not args.image_file:
            raise TGitlabError("missing_image_file", "--image-file is required", exit_code=EXIT_INVALID)
        p = Path(args.image_file)
        if not p.is_file() or p.stat().st_size == 0:
            raise TGitlabError("image_unreadable", f"Image file missing or empty: {args.image_file}", exit_code=EXIT_INVALID)
        alt = read_text_or_file(args.alt, getattr(args, "alt_file", None), "alt")
        return {"url": url, "image_file": str(p), "alt": alt, "plan": bool(args.plan)}

    if command == "rebase":
        url = parse_mr_url(args.url or "")["url"]
        sha = validate_sha(args.expected_sha) if args.expected_sha else None
        return {"url": url, "expected_sha": sha, "plan": bool(args.plan)}

    if command == "approve":
        return {"url": parse_mr_url(args.url or "")["url"], "expected_sha": validate_sha(args.expected_sha or ""), "plan": bool(args.plan)}

    if command in ("job-log", "job-retry"):
        jid = validate_job_id(args.job_id)
        out: dict[str, Any] = {"job_id": jid, "plan": bool(args.plan)}
        if args.url:
            out["url"] = parse_mr_url(args.url)["url"]
        elif args.host and args.project:
            out["host"] = validate_host(args.host)
            out["project"] = validate_project_path(args.project)
        else:
            raise TGitlabError("missing_project_scope", f"Pass --url or both --host and --project for {command}", exit_code=EXIT_INVALID)
        if command == "job-log" and args.expected_sha:
            out["expected_sha"] = validate_sha(args.expected_sha)
        return out

    if command == "read-chunk":
        if not args.handle:
            raise TGitlabError("missing_handle", "--handle is required", exit_code=EXIT_INVALID)
        if args.chunk is None or args.chunk < 1:
            raise TGitlabError("invalid_chunk", "--chunk must be >= 1", exit_code=EXIT_INVALID)
        return {"handle": args.handle, "chunk": int(args.chunk)}

    if command in ("status", "resume"):
        if not args.op_id:
            raise TGitlabError("missing_op_id", f"--op-id is required for {command}", exit_code=EXIT_INVALID)
        out = {"op_id": validate_op_id(args.op_id)}
        if command == "resume":
            if getattr(args, "reconcile_file", None):
                out["reconcile_file"] = str(args.reconcile_file)
            if getattr(args, "reconcile_b64", None):
                out["reconcile_b64"] = str(args.reconcile_b64)
        return out

    if command == "validate":
        target = args.target_command
        if not target or target == "validate":
            raise TGitlabError("missing_target_command", "--target-command must name a valid subcommand", exit_code=EXIT_INVALID)
        return {"target_command": target, "validated_params": extract_and_validate_params(target, args)}

    return {"baseline": args.baseline, "metrics_out": args.metrics_out}
