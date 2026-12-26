"""Fixture GitHub double for the mirror-mr tests (never production).

Implements the ``github_ops`` surface against a disposable JSON state file
(``MIRROR_FIXTURE_GITHUB``) plus the local bare repository standing in for
the private GitHub mirror (``MIRROR_FIXTURE_REMOTE``). SHAs are observed
with real ``git`` commands against that bare remote, so a pushed-but-
unrecorded ref is still evidence. ``MIRROR_FIXTURE_FAIL_AFTER_WRITE=1``
persists the PR write and then raises; ``MIRROR_FIXTURE_FAIL_DISCUSSION_
CONTAINS`` raises before a matching discussion write, proving checkpointed
partial-failure recovery.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

DETAIL_MAX = 400


class GithubError(Exception):
    """The fixture GitHub operation could not be proven."""


class PrIdentityConflict(GithubError):
    """Pre-write PR identity/state precondition failed."""

    def __init__(self, message: str, *, prewrite_conflict: bool = True):
        super().__init__(message)
        self.prewrite_conflict = prewrite_conflict


def _state_path() -> Path:
    path = os.environ.get("MIRROR_FIXTURE_GITHUB", "")
    if not path:
        raise GithubError("MIRROR_FIXTURE_GITHUB is not set")
    return Path(path)


def _load() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise GithubError(f"unreadable fixture PR state: {error}")


def _save(state: dict) -> None:
    _state_path().write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _remote() -> str:
    remote = os.environ.get("MIRROR_FIXTURE_REMOTE", "")
    if not remote:
        raise GithubError("MIRROR_FIXTURE_REMOTE is not set")
    return remote


def _remote_head(branch: str) -> str:
    proc = subprocess.run(
        ["git", "--git-dir", _remote(), "rev-parse", "--verify",
         f"refs/heads/{branch}"],
        capture_output=True, text=True, encoding="utf-8", errors="strict",
        check=False)
    if proc.returncode != 0:
        raise GithubError(f"fixture mirror has no {branch}")
    return proc.stdout.strip().lower()


def _pr_url(repo: str, number: int) -> str:
    return f"https://github.fixture.invalid/{repo}/pull/{number}"


def _require_repo(state: dict, repo: str) -> None:
    if repo != state.get("repo"):
        raise GithubError(f"unknown fixture mirror: {repo}")


def _maybe_fail_discussion(body: str) -> None:
    needle = os.environ.get("MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS", "")
    if needle and needle in str(body):
        raise GithubError("simulated discussion write failure")


def _comments(record: dict) -> dict:
    comments = record.get("comments")
    if isinstance(comments, dict):
        return comments
    if isinstance(comments, list):
        converted = {str(item.get("id")): item for item in comments
                     if isinstance(item, dict)}
        record["comments"] = converted
        return converted
    record["comments"] = {}
    return record["comments"]


_visibility_calls = 0


def repo_visibility(repo: str) -> str:
    global _visibility_calls
    _visibility_calls += 1
    if os.environ.get("MIRROR_FIXTURE_FAIL_VISIBILITY_AT") == str(_visibility_calls):
        raise GithubError("simulated visibility read failure")
    state = _load()
    _require_repo(state, repo)
    visibility = str(state.get("visibility") or "").lower()
    if not visibility:
        raise GithubError(f"fixture mirror {repo} reports no visibility")
    return visibility


def find_open_pr(repo: str, head: str, base: str) -> dict | None:
    state = _load()
    _require_repo(state, repo)
    matches = [record for record in state.get("prs", {}).values()
               if isinstance(record, dict) and record.get("state") == "open"
               and record.get("headRefName") == head
               and record.get("baseRefName") == base]
    if len(matches) > 1:
        raise GithubError(f"{len(matches)} open fixture PRs for {head} -> {base}")
    return dict(matches[0]) if matches else None


def create_pr(repo: str, title: str, body: str, base: str, head: str,
              draft: bool = False) -> dict:
    state = _load()
    _require_repo(state, repo)
    head_sha = _remote_head(head)
    base_sha = _remote_head(base)
    number = int(state.get("nextNumber", 1))
    state["nextNumber"] = number + 1
    record = {"url": _pr_url(repo, number), "number": number, "state": "open",
              "title": title, "body": body, "isDraft": bool(draft),
              "headRefName": head, "baseRefName": base,
              "headRefOid": head_sha, "baseRefOid": base_sha}
    _comments(record)
    state.setdefault("prs", {})[str(number)] = record
    _save(state)
    if os.environ.get("MIRROR_FIXTURE_FAIL_AFTER_WRITE") == "1":
        raise GithubError("simulated write loss after persist")
    return dict(record)


def read_pr(url: str) -> dict:
    state = _load()
    for record in state.get("prs", {}).values():
        if isinstance(record, dict) and record.get("url") == url:
            data = dict(record)
            data.setdefault("isDraft", False)
            data.setdefault("body", "")
            data.setdefault("title", "")
            data.setdefault("comments", {})
            return data
    raise GithubError(f"unknown fixture PR: {url}")


def _verify_expected_pr(url: str, record: dict, expected_pr: dict) -> None:
    """Verify second-snapshot PR identity/state before mutating fixture state."""
    checks = (
        ("number", lambda r, e: r.get("number") == e),
        ("state", lambda r, e: str(r.get("state") or "").upper() == str(e).upper()),
        ("headRefName", lambda r, e: r.get("headRefName") == e),
        ("baseRefName", lambda r, e: r.get("baseRefName") == e),
        ("headRefOid", lambda r, e: str(r.get("headRefOid") or "").lower() == str(e).lower()),
        ("baseRefOid", lambda r, e: str(r.get("baseRefOid") or "").lower() == str(e).lower()),
    )
    for key, predicate in checks:
        expected = expected_pr.get(key)
        if expected is not None and not predicate(record, expected):
            raise PrIdentityConflict(f"PR {key} mismatch for {url}", prewrite_conflict=True)
    if expected_pr.get("marker") is not None:
        lines = [ln.strip() for ln in str(record.get("body") or "").splitlines() if ln.strip()]
        if not lines or lines[0] != expected_pr.get("marker"):
            raise PrIdentityConflict(f"PR marker mismatch for {url}", prewrite_conflict=True)


def update_pr(repo: str, url: str, *, title: str | None = None,
              body: str | None = None, base: str | None = None,
              head: str | None = None, draft: bool | None = None,
              head_oid: str | None = None,
              base_oid: str | None = None,
              expected_pr: dict | None = None) -> dict:
    state = _load()
    _require_repo(state, repo)
    record = None
    for item in state.get("prs", {}).values():
        if isinstance(item, dict) and item.get("url") == url:
            record = item
            break
    if record is None:
        raise GithubError(f"unknown fixture PR: {url}")
    if expected_pr is not None:
        _verify_expected_pr(url, record, expected_pr)
    if title is not None:
        record["title"] = title
    if body is not None:
        record["body"] = body
    if base is not None:
        record["baseRefName"] = base
        if base_oid is None:
            try:
                base_oid = _remote_head(base)
            except GithubError:
                pass
    if head is not None:
        record["headRefName"] = head
        if head_oid is None:
            try:
                head_oid = _remote_head(head)
            except GithubError:
                pass
    if draft is not None:
        record["isDraft"] = bool(draft)
    if head_oid is not None:
        record["headRefOid"] = str(head_oid).lower()
    if base_oid is not None:
        record["baseRefOid"] = str(base_oid).lower()
    _save(state)
    return read_pr(url)


def _normalise_comment(comment_id: int, record: dict) -> dict:
    data = dict(record)
    data["id"] = int(data.get("id") or comment_id)
    data["comment_id"] = data["id"]
    data.setdefault("thread_id", f"gh-thread-{data['id']}")
    data.setdefault("body", "")
    data.setdefault("path", None)
    data.setdefault("line", None)
    data.setdefault("side", "RIGHT" if data.get("path") and data.get("line")
                    else None)
    data.setdefault("commit_id", None)
    data.setdefault("outdated", False)
    data.setdefault("hidden", False)
    data.setdefault("is_review", bool(data.get("path") and data.get("line")))
    data.setdefault("author", "mirror-fixture")
    return data


def list_pr_comments(repo: str, pr_number: int) -> list[dict]:
    if os.environ.get("MIRROR_FIXTURE_FAIL_LIST_COMMENTS") == "1":
        raise GithubError("simulated PR comment listing failure")
    state = _load()
    _require_repo(state, repo)
    record = state.get("prs", {}).get(str(int(pr_number)))
    if not isinstance(record, dict):
        raise GithubError(f"unknown fixture PR #{pr_number}")
    comments = _comments(record)
    rows = [_normalise_comment(int(key), value)
            for key, value in comments.items() if isinstance(value, dict)]
    rows.sort(key=lambda item: item["id"])
    return rows


def _new_comment(record: dict, body: str, *, thread_id: str | None = None,
                 path: str | None = None, line: int | None = None,
                 commit_id: str | None = None, outdated: bool = False,
                 in_reply_to_id: int | None = None,
                 side: str | None = None) -> dict:
    _maybe_fail_discussion(body)
    comments = _comments(record)
    next_id = int(record.get("nextCommentId")
                  or int(record.get("_nextCommentId") or 1000)) + 1
    if record.get("nextCommentId") is None:
        next_id = 1001
    record["nextCommentId"] = next_id
    is_review = bool(path and line)
    if side is None:
        side = "RIGHT" if is_review else None
    if thread_id is None:
        thread_id = (f"gh-thread-{next_id}" if is_review
                     else f"issue-thread-{next_id}")
    comment = {
        "id": next_id, "comment_id": next_id, "thread_id": thread_id,
        "body": body, "path": path, "line": line, "side": side,
        "commit_id": commit_id,
        "outdated": bool(outdated), "hidden": False, "is_review": is_review,
        "in_reply_to_id": in_reply_to_id, "author": "mirror-fixture",
    }
    comments[str(next_id)] = comment
    return dict(comment)


def create_discussion_comment(repo: str, pr_number: int, body: str, *,
                              path: str | None = None, line: int | None = None,
                              commit_id: str | None = None,
                              outdated: bool = False,
                              side: str = "RIGHT") -> dict:
    state = _load()
    _require_repo(state, repo)
    record = state.get("prs", {}).get(str(int(pr_number)))
    if not isinstance(record, dict):
        raise GithubError(f"unknown fixture PR #{pr_number}")
    side_value = str(side or "RIGHT").upper()
    if path and line and side_value not in ("LEFT", "RIGHT"):
        raise GithubError(f"unsupported fixture side: {side}")
    comment = _new_comment(record, body, path=path, line=line,
                           commit_id=commit_id, outdated=outdated,
                           side=side_value if path and line else None)
    _save(state)
    return comment


def reply_to_discussion_comment(repo: str, pr_number: int, thread_id: str,
                                parent_comment_id: int, body: str) -> dict:
    state = _load()
    _require_repo(state, repo)
    record = state.get("prs", {}).get(str(int(pr_number)))
    if not isinstance(record, dict):
        raise GithubError(f"unknown fixture PR #{pr_number}")
    parent = _comments(record).get(str(int(parent_comment_id)))
    if not isinstance(parent, dict):
        raise GithubError(f"fixture thread root {parent_comment_id} is missing")
    comment = _new_comment(
        record, body, thread_id=str(thread_id),
        path=parent.get("path"), line=parent.get("line"),
        side=parent.get("side"),
        commit_id=parent.get("commit_id"),
        outdated=bool(parent.get("outdated")),
        in_reply_to_id=int(parent_comment_id))
    comment["is_review"] = bool(parent.get("is_review"))
    _save(state)
    return comment


def _find_comment(state: dict, comment_id: int):
    for record in state.get("prs", {}).values():
        if not isinstance(record, dict):
            continue
        comment = _comments(record).get(str(int(comment_id)))
        if isinstance(comment, dict):
            return record, comment
    return None, None


def update_discussion_comment(repo: str, pr_number: int, comment_id: int,
                              body: str, *, path: str | None = None,
                              line: int | None = None,
                              commit_id: str | None = None,
                              outdated: bool = False,
                              thread_id: str | None = None) -> dict:
    state = _load()
    _require_repo(state, repo)
    record, comment = _find_comment(state, comment_id)
    if comment is None:
        raise GithubError(f"fixture comment {comment_id} is missing")
    if int(record.get("number", pr_number)) != int(pr_number):
        raise GithubError(f"fixture comment {comment_id} belongs to another PR")
    _maybe_fail_discussion(body)
    comment["body"] = body
    comment["outdated"] = bool(outdated)
    if comment.get("is_review"):
        if path is not None:
            comment["path"] = path
        if line is not None:
            comment["line"] = line
        if commit_id is not None:
            comment["commit_id"] = commit_id
    _save(state)
    return _normalise_comment(int(comment_id), comment)


def delete_discussion_comment(repo: str, pr_number: int,
                              comment_id: int, *,
                              thread_id: str | None = None) -> None:
    state = _load()
    _require_repo(state, repo)
    record, comment = _find_comment(state, comment_id)
    if comment is None:
        return
    if int(record.get("number", pr_number)) != int(pr_number):
        raise GithubError(f"fixture comment {comment_id} belongs to another PR")
    _comments(record).pop(str(int(comment_id)), None)
    _save(state)


def hide_discussion_comment(repo: str, pr_number: int, comment_id: int,
                            hidden: bool = True, *,
                            thread_id: str | None = None) -> dict:
    state = _load()
    _require_repo(state, repo)
    record, comment = _find_comment(state, comment_id)
    if comment is None:
        raise GithubError(f"fixture comment {comment_id} is missing")
    if int(record.get("number", pr_number)) != int(pr_number):
        raise GithubError(f"fixture comment {comment_id} belongs to another PR")
    comment["hidden"] = bool(hidden)
    _save(state)
    return _normalise_comment(int(comment_id), comment)


def mirror_refs(repo_dir: Path, remote: str = "origin") -> dict:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-remote", "--heads", remote],
        capture_output=True, text=True, encoding="utf-8", errors="strict",
        check=False)
    if proc.returncode != 0:
        raise GithubError((proc.stderr or proc.stdout).strip()[:DETAIL_MAX])
    refs: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            refs[parts[1][len("refs/heads/"):]] = parts[0].lower()
    return refs
