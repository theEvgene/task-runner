"""Bounded local t-jira read helpers for epic batch."""

from __future__ import annotations

import json
from typing import Any

from . import MAX_DESCRIPTION_CHARS
from .adapters import AdapterClient, failure_from_result
from .budget import clip_text, encoded_json


def value_of(
    fields: dict[str, Any], name: str, *, allow_partial_unobserved: bool = False
) -> Any:
    entry = fields.get(name) if isinstance(fields, dict) else None
    if isinstance(entry, dict):
        state = entry.get("state")
        if state in ("value", "empty") or (
            allow_partial_unobserved and state == "unobserved"
        ):
            return entry.get("value")
    return None


def epic_fields(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("fields"), dict):
        return {}
    fields = payload["fields"]
    summary = value_of(fields, "summary")
    status_obj = value_of(fields, "status")
    assignee = value_of(fields, "assignee")
    parent = value_of(fields, "parent")
    status = status_obj.get("name") if isinstance(status_obj, dict) else None
    out: dict[str, Any] = {}
    if isinstance(summary, str):
        out["summary"] = summary
    if isinstance(status, str):
        out["status"] = status
    if isinstance(assignee, dict):
        out["assignee"] = {
            k: assignee[k]
            for k in ("login", "displayName")
            if isinstance(assignee.get(k), str)
        }
    flagged = value_of(fields, "flagged")
    if flagged is not None:
        out["flagged"] = bool(flagged)
    if isinstance(parent, dict) and isinstance(parent.get("key"), str):
        out["parent"] = {"key": parent["key"]}
        if isinstance(parent.get("summary"), str):
            out["parent"]["summary"] = parent["summary"]
    return out


def subtask_entries_from_fields(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("fields"), dict):
        return []
    # t-jira read-fields keeps valid children in fields.subtasks.value with
    # state "unobserved" when sibling child entries are malformed.
    raw = value_of(
        payload["fields"], "subtasks", allow_partial_unobserved=True
    )
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        out.append(
            {
                "key": item["key"],
                "summary": item.get("summary") if isinstance(item.get("summary"), str) else None,
                "status": item.get("status") if isinstance(item.get("status"), str) else None,
            }
        )
    return out


def subtask_entries_from_extract(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    try:
        fields = payload["issue"]["resource"]["fields"]  # type: ignore[index]
    except (KeyError, TypeError):
        return []
    raw = fields.get("subtasks") if isinstance(fields, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        item_fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
        status = item_fields.get("status") if isinstance(item_fields.get("status"), dict) else {}
        out.append(
            {
                "key": item["key"],
                "summary": item_fields.get("summary") if isinstance(item_fields.get("summary"), str) else None,
                "status": status.get("name") if isinstance(status.get("name"), str) else None,
            }
        )
    return out


def extract_meta(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    meta: dict[str, Any] = {}
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    fields = {}
    if isinstance(issue.get("resource"), dict):
        fields = issue["resource"].get("fields") if isinstance(issue["resource"].get("fields"), dict) else {}
    if isinstance(fields.get("summary"), str):
        meta.setdefault("summary", fields["summary"])
    status = fields.get("status")
    if isinstance(status, dict) and isinstance(status.get("name"), str):
        meta.setdefault("status", status["name"])
    assignee = fields.get("assignee")
    if isinstance(assignee, dict):
        compact = {}
        for key in ("displayName", "name", "key"):
            if isinstance(assignee.get(key), str):
                compact[key] = assignee[key]
        if compact:
            meta.setdefault("assignee", compact)
    parent = fields.get("parent")
    if isinstance(parent, dict) and isinstance(parent.get("key"), str):
        meta.setdefault("parent", {"key": parent["key"]})
    desc = fields.get("description")
    if isinstance(desc, str) and desc.strip():
        meta["description_excerpt"] = clip_text(desc, MAX_DESCRIPTION_CHARS)
    comments = issue.get("comments")
    if isinstance(comments, list):
        meta["comments_count"] = len(comments)
    links = issue.get("issueLinks")
    if isinstance(links, list):
        keys = []
        for link in links:
            if isinstance(link, dict) and isinstance(link.get("issue"), dict):
                key = link["issue"].get("key")
                if isinstance(key, str) and key not in keys:
                    keys.append(key)
        if keys:
            meta["issue_links"] = keys[:20]
    completeness = payload.get("completeness")
    if isinstance(completeness, dict):
        compact: dict[str, Any] = {"comprehensive": bool(completeness.get("comprehensive"))}
        categories = completeness.get("categories")
        if isinstance(categories, dict):
            incomplete = sorted(
                str(name)
                for name, item in categories.items()
                if not isinstance(item, dict) or item.get("status") != "complete"
            )
            if incomplete:
                compact["incomplete_categories"] = incomplete
        meta["extract_completeness"] = compact
    return meta


def jira_address(chunk_id: str) -> dict[str, Any]:
    return {"kind": "jira_result", "id": chunk_id, "offset": 0}


def hydrate_stored_jira(
    client: AdapterClient,
    chunk_id: str,
    *,
    target: str,
    max_result_bytes: int,
    failures: list[dict[str, Any]],
    truncations: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str, bool]:
    chunks: list[str] = []
    offset = 0
    total = 0
    seen: set[int] = set()
    complete = False
    while offset >= 0 and offset not in seen:
        seen.add(offset)
        result = client.jira(["read-chunk", "--id", chunk_id, "--offset", str(offset)])
        failure = failure_from_result(
            result, stage="t-jira.read-chunk", target=f"{target}#offset={offset}"
        )
        if failure:
            failures.append(failure)
            break
        payload = result.payload if isinstance(result.payload, dict) else {}
        text = payload.get("text")
        if not isinstance(text, str):
            failures.append(
                {
                    "stage": "t-jira.read-chunk",
                    "target": target,
                    "code": "invalid_chunk_payload",
                    "exit_code": result.exit_code,
                    "message": "read-chunk returned no text",
                }
            )
            break
        chunks.append(text)
        total += len(text.encode("utf-8"))
        next_offset = payload.get("next_offset")
        if next_offset is None:
            if total > max_result_bytes:
                truncations.append(
                    {
                        "reason": "jira_result_limit_exceeded",
                        "target": target,
                        "limit_bytes": max_result_bytes,
                    }
                )
                break
            complete = True
            break
        if isinstance(next_offset, bool) or not isinstance(next_offset, int) or next_offset < 0:
            failures.append(
                {
                    "stage": "t-jira.read-chunk",
                    "target": target,
                    "code": "invalid_next_offset",
                    "exit_code": result.exit_code,
                    "message": "read-chunk returned an invalid next_offset",
                }
            )
            break
        if total >= max_result_bytes:
            truncations.append(
                {
                    "reason": "jira_result_limit_exceeded",
                    "target": target,
                    "limit_bytes": max_result_bytes,
                }
            )
            break
        offset = next_offset
    raw_text = "".join(chunks)
    if total > max_result_bytes:
        raw_text = (
            raw_text.encode("utf-8")[:max_result_bytes].decode(
                "utf-8", errors="ignore"
            )
        )
    if not complete:
        return None, raw_text, False
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        failures.append(
            {
                "stage": "t-jira.read-chunk",
                "target": target,
                "code": "invalid_stored_result_json",
                "exit_code": 0,
                "message": "stored Jira result did not parse as JSON",
            }
        )
        return None, raw_text, True
    return (parsed if isinstance(parsed, dict) else None), raw_text, True


def read_extract(
    client: AdapterClient,
    issue_key: str,
    *,
    max_result_bytes: int,
    failures: list[dict[str, Any]],
    truncations: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    result = client.jira(["extract", "--issue", issue_key])
    failure = failure_from_result(result, stage="t-jira.extract", target=issue_key)
    if failure:
        failures.append(failure)
    payload = result.payload if isinstance(result.payload, dict) else None
    if payload is None:
        return None, result.stderr or "", None
    if payload.get("stored") is True and isinstance(payload.get("id"), str):
        chunk_id = payload["id"]
        parsed, raw_text, complete = hydrate_stored_jira(
            client,
            chunk_id,
            target=issue_key,
            max_result_bytes=max_result_bytes,
            failures=failures,
            truncations=truncations,
        )
        address = jira_address(chunk_id)
        if parsed is not None:
            return parsed, raw_text, address
        if not complete:
            return None, raw_text, address
        return None, raw_text, address
    return payload, encoded_json(payload), None


def read_compact_fields(
    client: AdapterClient,
    issue_key: str,
    *,
    include_subtasks: bool,
    failures: list[dict[str, Any]],
) -> dict[str, Any] | None:
    field_list = "summary,status,assignee,flagged,parent"
    if include_subtasks:
        field_list += ",subtasks"
    result = client.jira(
        ["read-fields", "--issue", issue_key, "--fields", field_list]
    )
    failure = failure_from_result(
        result, stage="t-jira.read-fields", target=issue_key
    )
    if failure:
        failures.append(failure)
    return result.payload if isinstance(result.payload, dict) else None
