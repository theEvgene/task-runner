"""Offline CLI parameter extraction and validation."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pipeline_observer.gate import GateInputError, parse_profile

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

_PS_BARE_RE = re.compile(r"[A-Za-z0-9._:/@=-]+")
_TEXT_PAIRS = (
    ("title", "title_file"),
    ("body", "body_file"),
    ("description", "description_file"),
    ("alt", "alt_file"),
)
_INLINE_SAFE_MAX = 80
_INLINE_UNSAFE_CHARS = frozenset(('"', "'", "\n", "\r", "\t", "\x00"))


def ps_quote(value: str) -> str:
    """Quote a CLI argument safely for Windows PowerShell 5.1 (never emits raw double quotes)."""
    s = str(value)
    if s and _PS_BARE_RE.fullmatch(s):
        return s
    return "'" + s.replace("'", "''") + "'"


def _decode_position_b64(raw_b64: str) -> str:
    s = (raw_b64 or "").strip()
    if not s:
        raise TGitlabError("invalid_position_b64", "--position-b64 payload is empty", exit_code=EXIT_INVALID)
    try:
        padded = s + "=" * (-len(s) % 4)
        raw_bytes = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        return raw_bytes.decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError, UnicodeEncodeError) as exc:
        raise TGitlabError("invalid_position_b64", f"Invalid --position-b64 payload: {exc}", exit_code=EXIT_INVALID) from exc


def _materialize_validated_text(state_dir: Path, key: str, raw_bytes: bytes, digest: str) -> str:
    vdir = state_dir.resolve() / "validated"
    vdir.mkdir(parents=True, exist_ok=True)
    target = vdir / f"{key}-{digest[:16]}.txt"
    if target.is_file():
        try:
            if target.read_bytes() == raw_bytes:
                return str(target)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{key}-", suffix=".tmp", dir=os.fspath(vdir))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_bytes)
        os.replace(tmp_name, os.fspath(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(target)


def read_text_or_file(inline: str | None, file_path: str | None, label: str) -> str | None:
    if inline is not None and file_path is not None:
        raise TGitlabError("conflicting_text_options", f"Pass either --{label} or --{label}-file, not both", exit_code=EXIT_INVALID)
    if file_path is not None:
        p = Path(file_path)
        try:
            if not p.is_file():
                raise TGitlabError("file_not_found", f"--{label}-file not found: {file_path}", exit_code=EXIT_INVALID)
            return p.read_bytes().decode("utf-8") if label == "description" else p.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise TGitlabError(
                "file_decode_error",
                f"--{label}-file is not valid UTF-8: {file_path}",
                hint="Re-save the input file using UTF-8 encoding and retry.",
                details={"file": str(p), "error": str(exc)},
                exit_code=EXIT_INVALID,
            ) from exc
        except OSError as exc:
            raise TGitlabError(
                "file_read_error",
                f"Cannot read --{label}-file {file_path}: {exc}",
                hint="Check the file path and read permissions.",
                details={"file": str(p)},
                exit_code=EXIT_INVALID,
            ) from exc
    return inline


def extract_and_validate_params(command: str, args: argparse.Namespace) -> dict[str, Any]:
    if get_command_spec(command) is None:
        raise TGitlabError("unknown_command", f"Unknown command: {command}", exit_code=EXIT_INVALID)

    if command == "apply-commit":
        url = parse_mr_url(args.url or "")["url"]
        commit = (args.commit or "").strip()
        if not commit or commit.startswith("-"):
            raise TGitlabError("invalid_apply_commit", "--commit is required", exit_code=EXIT_INVALID)
        return {"url": url, "commit": commit}

    if command in ("overview", "diff", "close-mr", "source-identity"):
        return {"url": parse_mr_url(args.url or "")["url"], "plan": bool(args.plan)}

    if command == "discussions":
        raw_url = args.url or ""
        url = parse_mr_url(raw_url)["url"]
        fragment = urlsplit(raw_url).fragment
        match = re.fullmatch(r"note_([1-9][0-9]*)", fragment) if fragment else None
        if fragment and not match:
            raise TGitlabError("invalid_note_id", "Invalid MR note fragment", exit_code=EXIT_INVALID)
        note_id = (args.note_id or "").strip()
        if note_id and not re.fullmatch(r"[1-9][0-9]*", note_id):
            raise TGitlabError("invalid_note_id", "Invalid --note-id", exit_code=EXIT_INVALID)
        if match and note_id and match.group(1) != note_id:
            raise TGitlabError("selector_conflict", "Note selectors disagree", exit_code=EXIT_INVALID)
        disc = (args.discussion_id or "").strip()
        if disc and not re.fullmatch(r"[A-Za-z0-9_-]+", disc):
            raise TGitlabError("invalid_discussion_id", "Invalid --discussion-id", exit_code=EXIT_INVALID)
        note_id = note_id or (match.group(1) if match else None)
        if disc and note_id:
            raise TGitlabError("selector_conflict", "Choose one discussion selector", exit_code=EXIT_INVALID)
        result = {"url": url, "unresolved": bool(args.unresolved), "include_system": bool(args.include_system)}
        if disc:
            result["discussion_id"] = disc
        if note_id:
            result["note_id"] = note_id
        return result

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
        pos_b64 = getattr(args, "position_b64", None)
        pos_count = sum(1 for x in (pos_inline, pos_file, pos_b64) if x is not None)
        has_legacy = bool((args.path or "").strip()) or args.new_line is not None or bool((args.expected_sha or "").strip())
        if pos_count > 1 or (pos_count > 0 and has_legacy):
            raise TGitlabError(
                "conflicting_position_options",
                "Pass at most one of --position, --position-file, --position-b64, or (--path + --new-line + --expected-sha)",
                exit_code=EXIT_INVALID,
            )
        if pos_count == 1:
            pos_raw = _decode_position_b64(pos_b64) if pos_b64 is not None else read_text_or_file(pos_inline, pos_file, "position")
            pos_obj = parse_inline_position_input(pos_raw, mr_url=url)
            return {"url": url, "position": pos_obj, "body": body, "plan": bool(args.plan)}
        if not (args.path or "").strip():
            raise TGitlabError("missing_path", "--path or --position/--position-file/--position-b64 is required for comment-line", exit_code=EXIT_INVALID)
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
        desc = read_text_or_file(args.description, args.description_file, "description")
        if args.draft and args.ready:
            raise TGitlabError("conflicting_flags", "Pass either --draft or --ready, not both", exit_code=EXIT_INVALID)
        tgt = validate_branch(args.target_branch, "--target-branch") if args.target_branch else None
        return {
            "host": host, "project": project, "source_branch": src, "target_branch": tgt,
            "expected_sha": sha, "title": title.strip(), "description": desc or "",
            **({"explicit_empty_description": True} if desc == "" else {}),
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
        try:
            if not p.is_file() or p.stat().st_size == 0:
                raise TGitlabError("image_unreadable", f"Image file missing or empty: {args.image_file}", exit_code=EXIT_INVALID)
        except OSError as exc:
            raise TGitlabError("image_unreadable", f"Cannot access image file {args.image_file}: {exc}", exit_code=EXIT_INVALID) from exc
        alt = read_text_or_file(args.alt, getattr(args, "alt_file", None), "alt")
        return {"url": url, "image_file": str(p), "alt": alt, "plan": bool(args.plan)}

    if command == "rebase":
        url = parse_mr_url(args.url or "")["url"]
        sha = validate_sha(args.expected_sha) if args.expected_sha else None
        return {"url": url, "expected_sha": sha, "plan": bool(args.plan)}

    if command == "approve":
        return {"url": parse_mr_url(args.url or "")["url"], "expected_sha": validate_sha(args.expected_sha or ""), "plan": bool(args.plan)}

    if command == "pipeline-verify":
        max_polls = getattr(args, "max_polls", None)
        interval = getattr(args, "interval_seconds", None)
        if max_polls is not None and not 1 <= max_polls <= 60 or interval is not None and not 0 <= interval <= 60:
            raise TGitlabError("invalid_monitor_options", "max-polls must be 1-60 and interval-seconds 0-60", exit_code=EXIT_INVALID)
        if not args.profile_file:
            raise TGitlabError("missing_profile", "--profile-file is required", exit_code=EXIT_INVALID)
        try:
            profile_path = Path(args.profile_file).resolve()
            raw = profile_path.read_bytes()
        except OSError as exc:
            raise TGitlabError("profile_unreadable", "Cannot read required-check profile", exit_code=EXIT_INVALID) from exc
        digest = hashlib.sha256(raw).hexdigest()
        if args.profile_sha256 and args.profile_sha256.lower() != digest:
            raise TGitlabError("profile_digest_mismatch", "Required-check profile bytes have changed", exit_code=EXIT_INVALID)
        try:
            parse_profile(raw, profile_path)
        except GateInputError as exc:
            raise TGitlabError("invalid_profile", str(exc)[:300], exit_code=EXIT_INVALID) from exc
        return {
            "url": parse_mr_url(args.url or "")["url"],
            "expected_sha": validate_sha(args.expected_sha or ""),
            "profile_file": str(profile_path),
            "profile_sha256": digest,
            **({"max_polls": max_polls} if max_polls is not None else {}),
            **({"interval_seconds": interval} if interval is not None else {}),
            "plan": bool(args.plan),
        }

    if command in ("job-log", "job-retry"):
        jid = validate_job_id(args.job_id)
        out: dict[str, Any] = {"job_id": jid, "plan": bool(args.plan)}
        if args.url and (args.host or args.project):
            raise TGitlabError(
                "conflicting_project_scope",
                f"Pass either --url or (--host and --project), not both, for {command}",
                exit_code=EXIT_INVALID,
            )
        if args.url:
            out["url"] = parse_mr_url(args.url)["url"]
        elif args.host and args.project:
            out["host"] = validate_host(args.host)
            out["project"] = validate_project_path(args.project)
        else:
            raise TGitlabError("missing_project_scope", f"Pass --url or both --host and --project for {command}", exit_code=EXIT_INVALID)
        if command == "job-log" and args.expected_sha:
            out["expected_sha"] = validate_sha(args.expected_sha)
        if command == "job-log" and args.attempt_summary:
            out["attempt_summary"] = True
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
        validated = extract_and_validate_params(target, args)
        if target == "apply-commit":
            from .apply_commit import local_input
            validated["commit"] = local_input(Path.cwd(), validated["url"], validated["commit"])["inputCommit"]
        return {"target_command": target, "validated_params": validated}

    return {"baseline": args.baseline, "metrics_out": args.metrics_out}


def build_validate_result(
    target: str,
    vp: dict[str, Any],
    args: argparse.Namespace,
    state_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return bounded validated_params plus PowerShell-safe, replayable next_action from any cwd."""
    out_vp = dict(vp)
    if getattr(args, "op_id", None) and "op_id" not in out_vp:
        out_vp["op_id"] = validate_op_id(args.op_id)
    compact_args: dict[str, Any] = {}
    parts = ["t-gitlab", target]

    for key, flag in (
        ("url", "--url"),
        ("commit", "--commit"),
        ("host", "--host"),
        ("project", "--project"),
        ("source_branch", "--source-branch"),
        ("target_branch", "--target-branch"),
        ("discussion_id", "--discussion-id"),
        ("note_id", "--note-id"),
        ("handle", "--handle"),
        ("op_id", "--op-id"),
        ("path", "--path"),
        ("expected_sha", "--expected-sha"),
        ("profile_file", "--profile-file"),
        ("profile_sha256", "--profile-sha256"),
        ("reconcile_b64", "--reconcile-b64"),
    ):
        val = out_vp.get(key)
        if val is not None and val != "":
            sval = str(val)
            parts.extend([flag, ps_quote(sval)])
            compact_args[key] = sval

    for key, flag in (("job_id", "--job-id"), ("new_line", "--new-line"), ("chunk", "--chunk"), ("max_polls", "--max-polls"), ("interval_seconds", "--interval-seconds")):
        if out_vp.get(key) is not None:
            parts.extend([flag, str(out_vp[key])])
            compact_args[key] = out_vp[key]

    if out_vp.get("position") is not None:
        compact_args["position"] = out_vp["position"]
        pos_file = getattr(args, "position_file", None)
        if pos_file:
            abs_pos = str(Path(pos_file).resolve())
            parts.extend(["--position-file", ps_quote(abs_pos)])
            compact_args["position_file"] = abs_pos
        else:
            pos_json = json.dumps(out_vp["position"], ensure_ascii=True, separators=(",", ":"))
            pos_b64 = base64.urlsafe_b64encode(pos_json.encode("utf-8")).decode("ascii")
            parts.extend(["--position-b64", pos_b64])
            compact_args["position_b64"] = pos_b64

    if out_vp.get("image_file"):
        abs_img = str(Path(str(out_vp["image_file"])).resolve())
        out_vp["image_file"] = abs_img
        parts.extend(["--image-file", ps_quote(abs_img)])
        compact_args["image_file"] = abs_img

    if out_vp.get("reconcile_file"):
        abs_rec = str(Path(str(out_vp["reconcile_file"])).resolve())
        out_vp["reconcile_file"] = abs_rec
        parts.extend(["--reconcile-file", ps_quote(abs_rec)])
        compact_args["reconcile_file"] = abs_rec

    if target == "set-draft":
        parts.append("--draft" if out_vp.get("draft") else "--ready")
        compact_args["draft"] = bool(out_vp.get("draft"))
        compact_args["ready"] = bool(out_vp.get("ready"))
    elif target == "create-mr":
        parts.append("--draft" if out_vp.get("draft") else "--ready")
        compact_args["draft"] = bool(out_vp.get("draft"))
        compact_args["ready"] = bool(out_vp.get("ready"))
    elif target == "resolve":
        parts.append("--unresolve" if out_vp.get("unresolve") else "--resolved")
        compact_args["resolved"] = bool(out_vp.get("resolved"))
        compact_args["unresolve"] = bool(out_vp.get("unresolve"))

    for bkey, bflag in (
        ("unresolved", "--unresolved"),
        ("include_system", "--include-system"),
        ("allow_resolved", "--allow-resolved"),
    ):
        if out_vp.get(bkey):
            parts.append(bflag)
            compact_args[bkey] = True

    for k, file_attr in _TEXT_PAIRS:
        src_file = getattr(args, file_attr, None)
        if src_file is not None:
            try:
                raw_bytes = Path(src_file).read_bytes()
            except OSError as exc:
                raise TGitlabError("file_read_error", f"Cannot read --{k}-file {src_file}: {exc}", exit_code=EXIT_INVALID) from exc
            abs_file = str(Path(src_file).resolve())
            digest = hashlib.sha256(raw_bytes).hexdigest()
            out_vp.pop(k, None)
            out_vp[file_attr] = abs_file
            out_vp[f"{k}_bytes"] = len(raw_bytes)
            out_vp[f"{k}_sha256"] = digest
            parts.extend([f"--{k}-file", ps_quote(abs_file)])
            compact_args[file_attr] = abs_file
            compact_args[f"{k}_bytes"] = len(raw_bytes)
            compact_args[f"{k}_sha256"] = digest
        elif k in out_vp and out_vp[k] is not None:
            val = str(out_vp[k])
            if k == "description" and val == "" and not out_vp.get("explicit_empty_description"):
                continue
            safe_inline = len(val) <= _INLINE_SAFE_MAX and val.isascii() and not val.endswith("\\") and not any(c in _INLINE_UNSAFE_CHARS for c in val)
            if safe_inline:
                parts.append(f"--{k}={ps_quote(val)}")
                compact_args[k] = val
            else:
                raw_bytes = val.encode("utf-8")
                digest = hashlib.sha256(raw_bytes).hexdigest()
                try:
                    abs_file = _materialize_validated_text(state_dir, k, raw_bytes, digest)
                except OSError as exc:
                    raise TGitlabError("file_write_error", f"Cannot save validated {k}: {exc}", exit_code=EXIT_INVALID) from exc
                out_vp.pop(k, None)
                out_vp[file_attr] = abs_file
                out_vp[f"{k}_bytes"] = len(raw_bytes)
                out_vp[f"{k}_sha256"] = digest
                parts.extend([f"--{k}-file", ps_quote(abs_file)])
                compact_args[file_attr] = abs_file
                compact_args[f"{k}_bytes"] = len(raw_bytes)
                compact_args[f"{k}_sha256"] = digest

    if out_vp.get("plan"):
        parts.append("--plan")

    return out_vp, {
        "kind": target,
        "command": " ".join(parts),
        "reason": "Validated inputs ready to execute",
        "args": compact_args,
    }
