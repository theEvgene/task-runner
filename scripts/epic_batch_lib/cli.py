"""Bounded Lenovo-side batch reader for one epic, subtasks, and linked MR diffs."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_JIRA_RESULT_BYTES,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_DIFF_CHUNKS,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_MRS,
    DEFAULT_MAX_SUBTASKS,
    DEFAULT_TIMEOUT_SECONDS,
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN,
    MAX_MAX_BYTES,
    MAX_MESSAGE_CHARS,
    MIN_MAX_BYTES,
    SCHEMA_VERSION,
)
from .adapters import (
    AdapterClient,
    extract_mr_urls,
    normalize_issue_key,
)
from .budget import clip_text, encoded_json, fit_result, redact_secrets
from .jira_reads import (
    epic_fields,
    extract_meta,
    read_compact_fields,
    read_extract,
    subtask_entries_from_extract,
    subtask_entries_from_fields,
)
from .mr_reads import process_mr


class BatchArgError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - argparse hook
        raise BatchArgError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="epic_batch.py",
        description=(
            "Read one Jira epic, its subtasks, and OpenAPI/DTO MR diffs through "
            "existing local t-jira and t-gitlab CLIs. Emits one bounded safe JSON object."
        ),
        add_help=True,
    )
    parser.add_argument("--epic", required=True, help="LEL epic key (LEL-<digits>)")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--max-subtasks", type=int, default=DEFAULT_MAX_SUBTASKS)
    parser.add_argument("--max-mrs", type=int, default=DEFAULT_MAX_MRS)
    parser.add_argument("--max-diff-chunks", type=int, default=DEFAULT_MAX_DIFF_CHUNKS)
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-jira-result-bytes", type=int, default=DEFAULT_JIRA_RESULT_BYTES)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--chunk-dir", default=None, help="Optional t-gitlab chunk directory")
    return parser


def _bounded_int(name: str, value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise BatchArgError(f"{name} must be an integer in [{low}, {high}]")
    return value


def run_batch(
    args: argparse.Namespace,
    *,
    client: AdapterClient,
    epic_key: str,
) -> tuple[dict[str, Any], int]:
    max_bytes = args.max_bytes
    failures: list[dict[str, Any]] = []
    truncations: list[dict[str, Any]] = []
    next_actions: list[dict[str, Any]] = []

    epic_fields_payload = read_compact_fields(
        client, epic_key, include_subtasks=True, failures=failures
    )
    epic_detail: dict[str, Any] = {"key": epic_key}
    epic_detail.update(epic_fields(epic_fields_payload))

    extract_payload, extract_raw, extract_address = read_extract(
        client,
        epic_key,
        max_result_bytes=args.max_jira_result_bytes,
        failures=failures,
        truncations=truncations,
    )
    if extract_address:
        epic_detail["extract_address"] = extract_address
        chunk_id = extract_address["id"]
        next_actions.append(
            {
                "kind": "read_chunk",
                "command": f"t-jira read-chunk --id {chunk_id} --offset 0",
                "reason": "Read the stored Jira extract chunk by chunk",
                "args": {"id": chunk_id, "offset": 0},
            }
        )
    extracted_meta = extract_meta(extract_payload)
    for key, value in extracted_meta.items():
        if key not in epic_detail or epic_detail.get(key) in (None, {}, []):
            epic_detail[key] = value
    if extracted_meta:
        if "description_excerpt" in extracted_meta:
            epic_detail["description_excerpt"] = extracted_meta["description_excerpt"]
        if "comments_count" in extracted_meta:
            epic_detail["comments_count"] = extracted_meta["comments_count"]
        if "issue_links" in extracted_meta:
            epic_detail["issue_links"] = extracted_meta["issue_links"]
        if "extract_completeness" in extracted_meta:
            epic_detail["extract_completeness"] = extracted_meta["extract_completeness"]

    mr_urls = extract_mr_urls(extract_payload if extract_payload is not None else extract_raw)
    subtask_entries = subtask_entries_from_fields(epic_fields_payload)
    if not subtask_entries and extract_payload is not None:
        subtask_entries = subtask_entries_from_extract(extract_payload)
    if not subtask_entries and epic_fields_payload is None and extract_payload is None:
        failures.append(
            {
                "stage": "jira.epic",
                "target": epic_key,
                "code": "epic_unavailable",
                "exit_code": None,
                "message": "Neither read-fields nor extract returned epic data",
            }
        )

    all_subtasks = subtask_entries
    selected_subtasks = subtask_entries[: args.max_subtasks]
    if len(subtask_entries) > len(selected_subtasks):
        truncations.append(
            {
                "reason": "max_subtasks_exceeded",
                "limit": args.max_subtasks,
                "discovered": len(subtask_entries),
            }
        )
    details_subtasks: dict[str, Any] = {}
    for entry in selected_subtasks:
        raw_key = entry.get("key")
        try:
            sub_key = normalize_issue_key(str(raw_key))
        except ValueError:
            failures.append(
                {
                    "stage": "jira.subtask",
                    "target": str(raw_key),
                    "code": "invalid_subtask_key",
                    "exit_code": None,
                    "message": "Subtask key is not an LEL issue key",
                }
            )
            continue
        sub_fields_payload = read_compact_fields(
            client, sub_key, include_subtasks=False, failures=failures
        )
        sub_detail: dict[str, Any] = {"key": sub_key}
        if isinstance(entry.get("summary"), str):
            sub_detail["summary"] = entry["summary"]
        if isinstance(entry.get("status"), str):
            sub_detail["status"] = entry["status"]
        sub_detail.update(epic_fields(sub_fields_payload))
        sub_extract, sub_raw, sub_address = read_extract(
            client,
            sub_key,
            max_result_bytes=args.max_jira_result_bytes,
            failures=failures,
            truncations=truncations,
        )
        if sub_address:
            sub_detail["extract_address"] = sub_address
        sub_meta = extract_meta(sub_extract)
        if "description_excerpt" in sub_meta:
            sub_detail["description_excerpt"] = sub_meta["description_excerpt"]
        if "comments_count" in sub_meta:
            sub_detail["comments_count"] = sub_meta["comments_count"]
        if "extract_completeness" in sub_meta:
            sub_detail["extract_completeness"] = sub_meta["extract_completeness"]
        for found in extract_mr_urls(sub_extract if sub_extract is not None else sub_raw):
            if found not in mr_urls:
                mr_urls.append(found)
        details_subtasks[sub_key] = sub_detail

    selected_mrs = mr_urls[: args.max_mrs]
    if len(mr_urls) > len(selected_mrs):
        truncations.append(
            {
                "reason": "max_mrs_exceeded",
                "limit": args.max_mrs,
                "discovered": len(mr_urls),
            }
        )
    details_files: dict[str, Any] = {}
    details_mrs: dict[str, Any] = {}
    counter: dict[str, int] = {"files_omitted": 0}
    for url in selected_mrs:
        mr_entry = process_mr(
            client,
            url,
            max_diff_chunks=args.max_diff_chunks,
            max_files=args.max_files,
            files_details=details_files,
            failures=failures,
            truncations=truncations,
            counter=counter,
        )
        details_mrs[url] = mr_entry
        address = mr_entry.get("diff_address") if isinstance(mr_entry.get("diff_address"), dict) else None
        handle = address.get("handle") if isinstance(address, dict) else None
        if isinstance(handle, str) and handle and address.get("total_chunks"):
            command = f"t-gitlab read-chunk --handle {handle} --chunk 1"
            if client.chunk_dir:
                command += f" --chunk-dir {client.chunk_dir}"
            next_actions.append(
                {
                    "kind": "read_chunk",
                    "command": command,
                    "reason": "Read full MR diff chunks including all changed files",
                    "args": {"handle": handle, "chunk": 1},
                }
            )

    ok = not failures and not truncations
    mrs_read = sum(1 for item in details_mrs.values() if isinstance(item, dict) and item.get("ok") is True)
    summary: dict[str, Any] = {
        "epic": epic_key,
        "epic_summary": epic_detail.get("summary"),
        "epic_status": epic_detail.get("status"),
        "subtask_count": len(all_subtasks),
        "subtasks_selected": len(selected_subtasks),
        "subtasks_read": len(details_subtasks),
        "mr_count": len(mr_urls),
        "mrs_selected": len(selected_mrs),
        "mrs_read": mrs_read,
        "openapi_dto_files": len(details_files),
        "openapi_dto_files_omitted": counter.get("files_omitted", 0),
        "partial_failures": len(failures),
        "complete": ok,
        "truncated": bool(truncations),
        "max_bytes": max_bytes,
        "limits": {
            "max_bytes": max_bytes,
            "max_subtasks": args.max_subtasks,
            "max_mrs": args.max_mrs,
            "max_diff_chunks": args.max_diff_chunks,
            "max_files": args.max_files,
        },
    }
    recovery: dict[str, Any] = {
        "same_job_id_only": True,
        "resubmit": False,
        "instruction": (
            "On bridge_fetch_timeout or an interrupted fetch, re-read the original "
            "signed job_id result; never submit another job."
        ),
    }
    job_ids = [
        f["recovery"]["job_id"]
        for f in failures
        if isinstance(f.get("recovery"), dict) and isinstance(f["recovery"].get("job_id"), str)
    ]
    if job_ids:
        recovery["job_id"] = job_ids[0]
    result: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": ok,
        "epic": epic_key,
        "summary": summary,
        "details": {
            "epic": epic_detail,
            "subtasks": details_subtasks,
            "mrs": details_mrs,
            "files": details_files,
        },
        "failures": failures,
        "truncations": truncations,
        "recovery": recovery,
        "next_actions": next_actions[:20],
    }
    fitted = fit_result(result, max_bytes)
    any_timeout = any(
        isinstance(f, dict) and f.get("code") == "bridge_fetch_timeout"
        for f in failures
    )
    primary_failed = epic_fields_payload is None and extract_payload is None
    if primary_failed:
        exit_code = EXIT_UNKNOWN if any_timeout else EXIT_BLOCKED
    elif any_timeout:
        exit_code = EXIT_UNKNOWN
    elif fitted.get("ok") is True:
        exit_code = EXIT_OK
    else:
        exit_code = EXIT_INCOMPLETE
    return fitted, exit_code


def _error_payload(code: str, message: str, *, exit_code: int) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": False,
        "exit_code": exit_code,
        "error": {
            "code": code,
            "message": redact_secrets(clip_text(message, MAX_MESSAGE_CHARS)),
        },
        "recovery": {"same_job_id_only": True, "resubmit": False},
    }


def main(
    argv: list[str] | None = None,
    *,
    jira_argv: list[str] | None = None,
    gitlab_argv: list[str] | None = None,
    stdout: Any = None,
    env: dict[str, str] | None = None,
    repo_root: Path | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        try:
            epic_key = normalize_issue_key(args.epic)
        except ValueError as exc:
            raise BatchArgError(str(exc)) from exc
        _bounded_int("--max-bytes", args.max_bytes, MIN_MAX_BYTES, MAX_MAX_BYTES)
        _bounded_int("--max-subtasks", args.max_subtasks, 1, 500)
        _bounded_int("--max-mrs", args.max_mrs, 1, 100)
        _bounded_int("--max-diff-chunks", args.max_diff_chunks, 1, 500)
        _bounded_int("--max-files", args.max_files, 1, 500)
        _bounded_int("--max-jira-result-bytes", args.max_jira_result_bytes, 4096, 2_000_000)
        if isinstance(args.timeout, bool) or not (0 < float(args.timeout) <= 600):
            raise BatchArgError("--timeout must be > 0 and <= 600 seconds")
    except BatchArgError as exc:
        payload = _error_payload("invalid_arguments", str(exc), exit_code=EXIT_INVALID)
        out.write(encoded_json(payload) + "\n")
        return EXIT_INVALID

    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    client = AdapterClient(
        repo_root=root,
        timeout=args.timeout,
        chunk_dir=args.chunk_dir,
        jira_argv=jira_argv,
        gitlab_argv=gitlab_argv,
        env=env,
    )
    try:
        payload, exit_code = run_batch(args, client=client, epic_key=epic_key)
    except Exception as exc:  # pragma: no cover - defensive safety net
        payload = _error_payload(
            "internal_error",
            str(exc) or exc.__class__.__name__,
            exit_code=EXIT_BLOCKED,
        )
        exit_code = EXIT_BLOCKED
    out.write(encoded_json(payload) + "\n")
    return exit_code
