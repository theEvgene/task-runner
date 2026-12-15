"""Load and normalize GitHub review input for `t-gitlab transfer-review`."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .models import EXIT_BLOCKED, EXIT_INVALID, TGitlabError, parse_mr_url, validate_sha

INPUT_SCHEMA = "t-gitlab/transfer-review-input/1"
_GITLAB_MR_RE = re.compile(r"https://[^\s)<>\]]+/-/merge_requests/[1-9]\d*")
_GITHUB_PR_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/[0-9]+", re.I)


def _input_error(message: str, details: dict[str, Any] | None = None) -> TGitlabError:
    return TGitlabError("transfer_input_invalid", message, exit_code=EXIT_INVALID, details=details or {})


def _read_snapshot(path: str) -> dict[str, Any]:
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _input_error(f"--input-file is not valid UTF-8: {path}", {"error": str(exc)}) from exc
    except OSError as exc:
        raise TGitlabError("transfer_input_unreadable", f"Cannot read --input-file {path}: {exc}", exit_code=EXIT_INVALID) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _input_error(f"--input-file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _input_error("--input-file must contain a JSON object")
    schema = data.get("schema")
    if schema not in (None, INPUT_SCHEMA):
        raise _input_error(f"Unsupported input schema {schema!r}; expected {INPUT_SCHEMA}")
    return data


def _gh(args: list[str]) -> str:
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, check=False)
        output = (proc.stderr if proc.returncode and proc.stderr else proc.stdout).decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise TGitlabError(
            "github_read_failed", "GitHub CLI returned invalid UTF-8", exit_code=EXIT_BLOCKED
        ) from exc
    except OSError as exc:
        raise TGitlabError("github_read_failed", f"Cannot run gh for read-only GitHub review lookup: {exc}", exit_code=EXIT_BLOCKED) from exc
    if proc.returncode != 0:
        detail = (output or f"exit {proc.returncode}")[:300]
        raise TGitlabError("github_read_failed", f"GitHub read-only lookup failed: {detail}", exit_code=EXIT_BLOCKED)
    return output


def _gh_json(args: list[str]) -> Any:
    text = _gh(args)
    try:
        return json.loads(text or "[]")
    except json.JSONDecodeError as exc:
        raise TGitlabError("github_read_failed", f"GitHub returned invalid JSON: {exc}", exit_code=EXIT_BLOCKED) from exc


def _flatten_pages(data: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list):
                rows.extend(entry for entry in item if isinstance(entry, dict))
            elif isinstance(item, dict):
                rows.append(item)
    return rows


def _load_live_snapshot(pr: int) -> dict[str, Any]:
    meta = _gh_json(["pr", "view", str(pr), "--json", "number,url,body,headRefOid"])
    if not isinstance(meta, dict) or not meta.get("url"):
        raise TGitlabError("github_read_failed", f"Could not read GitHub PR #{pr}", exit_code=EXIT_BLOCKED)
    match = _GITHUB_PR_RE.match(str(meta.get("url") or ""))
    if match is None:
        raise TGitlabError("github_read_failed", f"Unexpected GitHub PR URL: {meta.get('url')!r}", exit_code=EXIT_BLOCKED)
    repo = f"{match.group(1)}/{match.group(2)}"
    body = str(meta.get("body") or "")
    markers = [line.removeprefix("Mirror of ").strip() for line in body.splitlines() if line.startswith("Mirror of ")]
    mr_match = _GITLAB_MR_RE.fullmatch(markers[0]) if len(markers) == 1 else None
    raw_comments = _flatten_pages(
        _gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr}/comments"])
    )
    top: dict[Any, dict[str, Any]] = {}
    replies: dict[Any, list[dict[str, Any]]] = {}
    for item in raw_comments:
        parent = item.get("in_reply_to_id")
        if parent is None:
            top[item.get("id")] = item
        else:
            replies.setdefault(parent, []).append(item)
    comments: list[dict[str, Any]] = []
    for index, (comment_id, item) in enumerate(top.items(), 1):
        author = (item.get("user") or {}).get("login") if isinstance(item.get("user"), dict) else None
        thread = sorted(replies.get(comment_id, []), key=lambda row: str(row.get("created_at") or ""))
        response: str | None = None
        for reply in reversed(thread):
            login = (reply.get("user") or {}).get("login") if isinstance(reply.get("user"), dict) else None
            login_text = str(login or "")
            if login_text and login_text != author and not login_text.endswith("[bot]"):
                response = str(reply.get("body") or "")
                break
        comments.append(
            {
                "id": f"C{index}",
                "github_id": comment_id,
                "body": str(item.get("body") or ""),
                "path": item.get("path"),
                "new_line": item.get("line") if item.get("line") is not None else item.get("original_line"),
                "response": response,
                "author": author,
            }
        )
    return {
        "schema": INPUT_SCHEMA,
        "pr": pr,
        "mr_url": mr_match.group(0) if mr_match else None,
        "comments": comments,
    }


def _optional_text(obj: dict[str, Any], keys: tuple[str, ...], label: str) -> str | None:
    for key in keys:
        if key in obj:
            value = obj[key]
            if value is None:
                return None
            if not isinstance(value, str):
                raise _input_error(f"{label} must be a string", {"field": key})
            return value
    return None


def _response_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("body", "response", "text", "reply"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
        return None
    if isinstance(raw, list):
        texts = [_response_text(item) for item in raw]
        present = [text for text in texts if text is not None]
        return present[-1] if present else None
    raise _input_error("Comment response must be a string, object, or list of responses")


def _normalize_comment(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _input_error(f"Comment #{index} must be an object")
    ref = str(raw.get("id") or raw.get("ref") or f"C{index}").strip()
    if not ref:
        raise _input_error(f"Comment #{index} has an empty id")
    body = raw.get("body")
    if not isinstance(body, str):
        raise _input_error(f"Comment {ref}: body must be a string", {"comment": ref})
    path = raw.get("path") if raw.get("path") is not None else raw.get("new_path")
    if not isinstance(path, str) or not path.strip():
        raise _input_error(f"Comment {ref}: path must be a non-empty string", {"comment": ref})
    line_raw = raw.get("new_line") if raw.get("new_line") is not None else raw.get("line")
    if isinstance(line_raw, bool) or not isinstance(line_raw, int) or line_raw < 1:
        raise _input_error(f"Comment {ref}: new_line/line must be a positive integer", {"comment": ref})
    line_text = raw.get("line_text")
    if line_text is not None and not isinstance(line_text, str):
        raise _input_error(f"Comment {ref}: line_text must be a string", {"comment": ref})
    response_raw = None
    for key in ("response", "user_response", "reply", "owner_response"):
        if key in raw:
            response_raw = raw[key]
            break
    response = _response_text(response_raw)
    edited_body = _optional_text(
        raw, ("edited_body", "editedBody", "final_body", "rewrite_body", "body_edited"), f"Comment {ref} edited body"
    )
    comment_sha_raw = _optional_text(raw, ("expected_sha", "sha"), f"Comment {ref} sha")
    comment_sha = validate_sha(comment_sha_raw, f"comment {ref} sha") if comment_sha_raw else None
    flag_keys = ("service_message", "agent_service", "is_service_message", "is_agent_message")
    return {
        "id": ref,
        "body": body,
        "path": path,
        "new_line": int(line_raw),
        "line_text": line_text,
        "response": response,
        "edited_body": edited_body,
        "service_message": any(bool(raw.get(key)) for key in flag_keys),
        "author": raw.get("author") if isinstance(raw.get("author"), str) else None,
        "github_id": raw.get("github_id"),
        "expected_sha": comment_sha,
    }


def validate_transfer_params(args: Any) -> dict[str, Any]:
    """Validate CLI flags for transfer-review and return normalized params."""
    if bool(args.apply) == bool(args.plan):
        raise TGitlabError(
            "invalid_transfer_action",
            "Pass exactly one of --plan or --apply for transfer-review",
            exit_code=EXIT_INVALID,
        )
    pr = args.pr
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise TGitlabError("invalid_pr_number", "--pr must be a positive GitHub pull request number", exit_code=EXIT_INVALID)
    input_path = None
    if getattr(args, "input_file", None):
        p = Path(args.input_file)
        if not p.is_file():
            raise TGitlabError("file_not_found", f"--input-file not found: {args.input_file}", exit_code=EXIT_INVALID)
        input_path = str(p.resolve())
    url = parse_mr_url(args.url or "")["url"] if getattr(args, "url", None) else None
    sha = validate_sha(args.expected_sha, "--expected-sha") if getattr(args, "expected_sha", None) else None
    return {
        "pr": pr,
        "plan": bool(args.plan),
        "apply": bool(args.apply),
        "url": url,
        "input_file": input_path,
        "expected_sha": sha,
    }


def load_review_input(params: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized review snapshot from --input-file or read-only gh lookup."""
    pr = int(params["pr"])
    input_file = params.get("input_file")
    if input_file:
        snapshot = _read_snapshot(str(input_file))
        source = "input-file"
    else:
        snapshot = _load_live_snapshot(pr)
        source = "live-github"
        if not params.get("url") and not snapshot.get("mr_url"):
            raise _input_error("Expected exactly one 'Mirror of <MR_URL>' line in the PR body or explicit --url")
    if snapshot.get("pr") is not None and int(snapshot["pr"]) != pr:
        raise TGitlabError(
            "transfer_pr_mismatch",
            f"Review snapshot belongs to PR #{snapshot['pr']}, requested --pr {pr}",
            exit_code=EXIT_INVALID,
        )
    mr_url = params.get("url")
    if not mr_url:
        mr_url = snapshot.get("mr_url")
    if not mr_url and isinstance(snapshot.get("mr"), dict):
        mr_url = snapshot["mr"].get("url")
    canonical_mr = parse_mr_url(str(mr_url or ""))["url"]
    expected_sha = params.get("expected_sha")
    if not expected_sha:
        mr_obj = snapshot.get("mr") if isinstance(snapshot.get("mr"), dict) else {}
        for value in (
            snapshot.get("expected_sha"),
            snapshot.get("mr_sha"),
            snapshot.get("sha"),
            snapshot.get("head_sha"),
            mr_obj.get("sha"),
            mr_obj.get("head_sha"),
        ):
            if value:
                expected_sha = validate_sha(str(value), "input expected_sha")
                break
    raw_comments = snapshot.get("comments")
    if raw_comments is None and isinstance(snapshot.get("review"), dict):
        raw_comments = snapshot["review"].get("comments")
    if raw_comments is None:
        raw_comments = snapshot.get("review_comments")
    if not isinstance(raw_comments, list):
        raise _input_error("Review snapshot must contain a comments array")
    comments = [_normalize_comment(item, index) for index, item in enumerate(raw_comments, 1)]
    return {
        "schema": INPUT_SCHEMA,
        "source": source,
        "pr": pr,
        "mr_url": canonical_mr,
        "expected_sha": expected_sha,
        "comments": comments,
    }
