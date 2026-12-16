from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from .diff_parser import new_side_line_text, parse_unidiff_new_lines
from .models import EXIT_BLOCKED, EXIT_INVALID, TGitlabError, parse_mr_url, validate_sha

INPUT_SCHEMA = "t-gitlab/transfer-review-input/1"
_GITLAB_MR_RE = re.compile(r"https://[^\s)<>\]]+/-/merge_requests/[1-9]\d*")
_GITHUB_PR_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/pull/([1-9][0-9]*)(?:/|$)", re.I
)
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _input_error(message: str, details: dict[str, Any] | None = None) -> TGitlabError:
    return TGitlabError("transfer_input_invalid", message, exit_code=EXIT_INVALID, details=details or {})


def _comment_error(comment_id: Any, message: str, **details: Any) -> TGitlabError:
    return _input_error(f"Comment {comment_id}: {message}", {"github_id": comment_id, **details})


def _validate_repo(repo: Any) -> str:
    if repo is None or (isinstance(repo, str) and not repo.strip()):
        raise TGitlabError("missing_repo", "--repo <owner/name> is required for live GitHub reads", exit_code=EXIT_INVALID)
    cleaned = repo.strip() if isinstance(repo, str) else ""
    if (not _GITHUB_REPO_RE.fullmatch(cleaned) or any(part in (".", "..") for part in cleaned.split("/"))):
        raise TGitlabError("invalid_repo", f"--repo must be a GitHub owner/name repository, got {repo!r}", exit_code=EXIT_INVALID)
    return cleaned


def _read_snapshot(path: str) -> dict[str, Any]:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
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
        raise TGitlabError("github_read_failed", "GitHub CLI returned invalid UTF-8", exit_code=EXIT_BLOCKED) from exc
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


def _user_login(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("login")
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _is_bot_login(login: str | None) -> bool:
    if not login:
        return True
    lowered = login.lower()
    return lowered.endswith("[bot]") or lowered in ("github-actions", "dependabot", "renovate")


def _trusted_pr_author(meta: dict[str, Any]) -> str | None:
    for key in ("author", "user", "authorLogin", "author_login"):
        if key not in meta:
            continue
        raw = meta.get(key)
        if isinstance(raw, dict) and str(raw.get("type") or "").lower() == "bot":
            return None
        login = _user_login(raw)
        return login if login and not _is_bot_login(login) else None
    return None


def _load_live_snapshot(pr: int, repo: Any = None) -> dict[str, Any]:
    repo_clean = _validate_repo(repo)
    meta = _gh_json(["pr", "view", str(pr), "--repo", repo_clean, "--json", "number,url,body,headRefOid,author"])
    if not isinstance(meta, dict) or not meta.get("url"):
        raise TGitlabError("github_read_failed", f"Could not read GitHub PR #{pr} in {repo_clean}", exit_code=EXIT_BLOCKED)
    match = _GITHUB_PR_RE.match(str(meta.get("url") or ""))
    if match is None:
        raise TGitlabError("github_read_failed", f"Unexpected GitHub PR URL: {meta.get('url')!r}", exit_code=EXIT_BLOCKED)
    url_repo = f"{match.group(1)}/{match.group(2)}"
    if url_repo.lower() != repo_clean.lower():
        raise TGitlabError(
            "github_read_failed",
            f"GitHub PR URL {meta.get('url')!r} belongs to {url_repo}, not --repo {repo_clean}",
            exit_code=EXIT_BLOCKED,
            details={"repo": repo_clean, "url": meta.get("url")},
        )
    if int(match.group(3)) != pr or (meta.get("number") is not None and int(meta["number"]) != pr):
        got = match.group(3) if int(match.group(3)) != pr else meta["number"]
        raise TGitlabError("transfer_pr_mismatch", f"GitHub metadata belongs to PR #{got}, requested --pr {pr}", exit_code=EXIT_INVALID)
    body = str(meta.get("body") or "")
    markers = [line.removeprefix("Mirror of ").strip() for line in body.splitlines() if line.startswith("Mirror of ")]
    mr_match = _GITLAB_MR_RE.fullmatch(markers[0]) if len(markers) == 1 else None
    head_sha: str | None = None
    head_raw = meta.get("headRefOid")
    if head_raw is not None and str(head_raw).strip():
        try:
            head_sha = validate_sha(str(head_raw).strip(), "GitHub PR headRefOid")
        except TGitlabError as exc:
            raise TGitlabError("github_read_failed", f"GitHub PR headRefOid is invalid: {head_raw!r}", exit_code=EXIT_BLOCKED) from exc
    raw_comments = _flatten_pages(_gh_json(["api", "--paginate", "--slurp", f"repos/{repo_clean}/pulls/{pr}/comments"]))
    seen_raw_ids: set[str] = set()
    for item in raw_comments:
        raw_id = item.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)) or not str(raw_id).strip():
            raise _input_error("GitHub review comment is missing an id")
        key = str(raw_id)
        if key in seen_raw_ids:
            raise _input_error(f"Duplicate GitHub review comment id {raw_id}; refusing ambiguous input", {"github_id": raw_id})
        seen_raw_ids.add(key)
    if raw_comments and not head_sha:
        raise TGitlabError("github_read_failed", "GitHub PR headRefOid is unavailable; cannot verify review comment revision", exit_code=EXIT_BLOCKED)
    trusted_author = _trusted_pr_author(meta)
    trusted_lower = trusted_author.lower() if trusted_author else None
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
        line_raw = item.get("line")
        if line_raw is None:
            raise _input_error(
                f"Comment {comment_id} is outdated: GitHub line is null; refusing fallback to original_line",
                {"github_id": comment_id, "reason": "outdated_comment"},
            )
        if isinstance(line_raw, bool) or not isinstance(line_raw, int) or line_raw < 1:
            raise _comment_error(comment_id, "line must be a positive integer")
        side_raw = item.get("side")
        if not isinstance(side_raw, str) or side_raw.strip().upper() != "RIGHT":
            raise _comment_error(comment_id, "only verified RIGHT-side diff positions can be transferred", side=side_raw)
        commit_raw = item.get("commit_id")
        if not isinstance(commit_raw, str) or not commit_raw.strip():
            raise _comment_error(comment_id, "commit_id is required to verify the reviewed revision")
        try:
            commit = validate_sha(commit_raw, f"comment {comment_id} commit_id")
        except TGitlabError as exc:
            raise _comment_error(comment_id, "commit_id must be a 40-hex revision") from exc
        if head_sha is not None and commit != head_sha:
            raise _comment_error(
                comment_id,
                f"was made on revision {commit}, expected current PR head {head_sha}",
                commit_id=commit,
                head_sha=head_sha,
                reason="stale_revision",
            )
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            raise _comment_error(comment_id, "path must be a non-empty string")
        line_text: str | None = None
        hunk = item.get("diff_hunk")
        if isinstance(hunk, str) and hunk.strip():
            if line_raw not in parse_unidiff_new_lines(hunk):
                raise _comment_error(
                    comment_id,
                    f"line {line_raw} is not a current RIGHT-side added or context hunk line",
                    path=path,
                    new_line=line_raw,
                )
            line_text = new_side_line_text(hunk, line_raw)
        author = _user_login(item.get("user"))
        thread = sorted(replies.get(comment_id, []), key=lambda row: str(row.get("created_at") or ""))
        response: str | None = None
        decision_author: str | None = None
        for reply in reversed(thread):
            reply_user = reply.get("user")
            if isinstance(reply_user, dict) and str(reply_user.get("type") or "").lower() == "bot":
                continue
            login = _user_login(reply_user)
            if not login or _is_bot_login(login) or not trusted_lower or login.lower() != trusted_lower:
                continue
            response = str(reply.get("body") or "")
            decision_author = login
            break
        comments.append(
            {
                "id": f"C{index}",
                "github_id": comment_id,
                "body": str(item.get("body") or ""),
                "path": path,
                "new_line": line_raw,
                "line_text": line_text,
                "response": response,
                "author": author,
                "commit_id": commit,
                "side": "RIGHT",
                "expected_sha": commit,
                "decision_author": decision_author,
            }
        )
    return {
        "schema": INPUT_SCHEMA,
        "pr": pr,
        "repo": repo_clean,
        "mr_url": mr_match.group(0) if mr_match else None,
        "expected_sha": head_sha,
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
    if raw is None or isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("body", "response", "text", "reply"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
        return None
    if isinstance(raw, list):
        present = [text for text in (_response_text(item) for item in raw) if text is not None]
        return present[-1] if present else None
    raise _input_error("Comment response must be a string, object, or list of responses")


def _normalize_comment(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _input_error(f"Comment #{index} must be an object")
    ref = str(raw.get("id") or raw.get("ref") or f"C{index}").strip()
    if not ref:
        raise _input_error(f"Comment #{index} has an empty id")

    def err(message: str, **details: Any) -> TGitlabError:
        return _input_error(f"Comment {ref}: {message}", {"comment": ref, **details})

    body = raw.get("body")
    if not isinstance(body, str):
        raise err("body must be a string")
    path = raw.get("path") if raw.get("path") is not None else raw.get("new_path")
    if not isinstance(path, str) or not path.strip():
        raise err("path must be a non-empty string")
    line_raw = raw.get("new_line") if raw.get("new_line") is not None else raw.get("line")
    if line_raw is None:
        suffix = "original_line fallback is forbidden" if raw.get("original_line") is not None else "outdated or missing"
        raise err(f"line is null (outdated); {suffix}", reason="outdated_comment")
    if isinstance(line_raw, bool) or not isinstance(line_raw, int) or line_raw < 1:
        raise err("new_line/line must be a positive integer")
    if "side" in raw or "diff_side" in raw:
        side_raw = raw.get("side", raw.get("diff_side"))
        if not isinstance(side_raw, str) or side_raw.strip().upper() != "RIGHT":
            raise err("only RIGHT-side diff positions are supported", side=side_raw)
    line_text = raw.get("line_text")
    if line_text is not None and not isinstance(line_text, str):
        raise err("line_text must be a string")
    response_raw = None
    for key in ("response", "user_response", "reply", "owner_response"):
        if key in raw:
            response_raw = raw[key]
            break
    edited_body = _optional_text(
        raw, ("edited_body", "editedBody", "final_body", "rewrite_body", "body_edited"), f"Comment {ref} edited body"
    )
    comment_sha_raw = _optional_text(raw, ("expected_sha", "sha"), f"Comment {ref} sha")
    comment_sha = validate_sha(comment_sha_raw, f"comment {ref} sha") if comment_sha_raw else None
    commit_raw = _optional_text(raw, ("commit_id", "commit", "commit_sha"), f"Comment {ref} commit")
    commit_id = validate_sha(commit_raw, f"comment {ref} commit_id") if commit_raw else None
    if comment_sha is not None and commit_id is not None and comment_sha != commit_id:
        raise err(
            f"was made on revision {commit_id}, expected {comment_sha}",
            commit_id=commit_id,
            expected_sha=comment_sha,
            reason="stale_revision",
        )
    decision_author_raw = raw.get("decision_author")
    decision_author = decision_author_raw if isinstance(decision_author_raw, str) and decision_author_raw.strip() else None
    flag_keys = ("service_message", "agent_service", "is_service_message", "is_agent_message")
    github_id = raw.get("github_id")
    if isinstance(github_id, bool) or (github_id is not None and (not isinstance(github_id, (int, str)) or not str(github_id).strip())):
        raise err("github_id must be a string or integer")
    return {
        "id": ref,
        "body": body,
        "path": path,
        "new_line": int(line_raw),
        "side": "RIGHT",
        "line_text": line_text,
        "response": _response_text(response_raw),
        "edited_body": edited_body,
        "service_message": any(bool(raw.get(key)) for key in flag_keys),
        "author": raw.get("author") if isinstance(raw.get("author"), str) else None,
        "decision_author": decision_author,
        "github_id": github_id,
        "commit_id": commit_id,
        "expected_sha": comment_sha if comment_sha is not None else commit_id,
    }


def validate_transfer_params(args: Any) -> dict[str, Any]:
    if bool(args.apply) == bool(args.plan):
        raise TGitlabError("invalid_transfer_action", "Pass exactly one of --plan or --apply for transfer-review", exit_code=EXIT_INVALID)
    pr = args.pr
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise TGitlabError("invalid_pr_number", "--pr must be a positive GitHub pull request number", exit_code=EXIT_INVALID)
    input_path = None
    if getattr(args, "input_file", None):
        p = Path(args.input_file)
        if not p.is_file():
            raise TGitlabError("file_not_found", f"--input-file not found: {args.input_file}", exit_code=EXIT_INVALID)
        input_path = str(p.resolve())
    repo_raw = getattr(args, "repo", None)
    repo = _validate_repo(repo_raw) if repo_raw is not None else None
    if not input_path and not repo:
        raise TGitlabError(
            "missing_repo",
            "--repo <owner/name> is required for live GitHub reads; pass explicit repository or --input-file",
            exit_code=EXIT_INVALID,
        )
    url = parse_mr_url(args.url or "")["url"] if getattr(args, "url", None) else None
    sha = validate_sha(args.expected_sha, "--expected-sha") if getattr(args, "expected_sha", None) else None
    return {
        "pr": pr,
        "repo": repo,
        "plan": bool(args.plan),
        "apply": bool(args.apply),
        "url": url,
        "input_file": input_path,
        "expected_sha": sha,
    }


def snapshot_json(snapshot: dict[str, Any]) -> str:
    payload = {
        "schema": INPUT_SCHEMA,
        "pr": snapshot.get("pr"),
        "mr_url": snapshot.get("mr_url"),
        "expected_sha": snapshot.get("expected_sha"),
        "comments": snapshot.get("comments") or [],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def prepare_bridge_transfer_input(params: dict[str, Any], *, cfg: dict[str, Any], op_id: str) -> dict[str, Any]:
    if params.get("input_file"):
        return params
    snapshot = load_review_input(params)
    from .bridge_stage import _stage_text_file

    content = snapshot_json(snapshot)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    dell_path, lenovo_path = _stage_text_file(
        content=content,
        prefix="transfer-input",
        cfg=cfg,
        op_id=op_id,
        stage_name=f"t-gitlab-{op_id}-{digest}.json",
    )
    return {
        **params,
        "input_file": lenovo_path,
        "input_file_prestaged": True,
        "input_file_dell": str(dell_path),
    }


def load_review_input(params: dict[str, Any]) -> dict[str, Any]:
    pr = int(params["pr"])
    input_file = params.get("input_file")
    if input_file:
        snapshot = _read_snapshot(str(input_file))
        source = "input-file"
    else:
        snapshot = _load_live_snapshot(pr, params.get("repo"))
        source = "live-github"
        if not params.get("url") and not snapshot.get("mr_url"):
            raise _input_error("Expected exactly one 'Mirror of <MR_URL>' line in the PR body or explicit --url")
    if snapshot.get("pr") is not None and int(snapshot["pr"]) != pr:
        raise TGitlabError("transfer_pr_mismatch", f"Review snapshot belongs to PR #{snapshot['pr']}, requested --pr {pr}", exit_code=EXIT_INVALID)
    mr_url = params.get("url") or snapshot.get("mr_url")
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
    counts = Counter(str(comment["id"]) for comment in comments)
    duplicates = sorted(cid for cid, count in counts.items() if count > 1)
    if duplicates:
        raise _input_error("Duplicate comment IDs in review snapshot", {"duplicate_ids": duplicates})
    seen_github: set[str] = set()
    for comment in comments:
        github_id = comment.get("github_id")
        if github_id is not None:
            github_key = str(github_id)
            if github_key in seen_github:
                raise _input_error(f"Duplicate github_id {github_id!r}; refusing ambiguous review input", {"github_id": github_id})
            seen_github.add(github_key)
    return {
        "schema": INPUT_SCHEMA,
        "source": source,
        "pr": pr,
        "mr_url": canonical_mr,
        "expected_sha": expected_sha,
        "comments": comments,
    }
