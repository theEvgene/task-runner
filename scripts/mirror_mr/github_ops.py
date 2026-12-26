"""GitHub operations for the MR mirror routes.

Production implementation through the ``gh`` CLI (no UI automation): the
operator's authenticated ``gh`` context owns the credentials, and this
module passes repository names only. Every function fails closed with
``GithubError``; callers decide the verdict. A fixture double with the same
function names stands in for tests (see ``tests/mirror_mr``).

All subprocess I/O is strict UTF-8.  ``errors="replace"`` is deliberately
absent so Cyrillic titles, descriptions, and discussion bodies can never be
silently rewritten with U+FFFD on a Windows console code page.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

DETAIL_MAX = 400


class GithubError(Exception):
    """A GitHub read or write that cannot be proven."""


class PrIdentityConflict(GithubError):
    """Pre-write PR identity or state verification failed before any edit."""

    prewrite_conflict = True


def _gh(*args: str, input_text: str | None = None) -> str:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    try:
        input_bytes = (
            None if input_text is None
            else input_text.encode("utf-8", errors="strict")
        )
        proc = subprocess.run(
            ["gh", *args], input=input_bytes, capture_output=True,
            check=False, env=env)
        stdout = proc.stdout.decode("utf-8", errors="strict")
        stderr = proc.stderr.decode("utf-8", errors="strict")
    except UnicodeError as error:
        raise GithubError(f"gh returned non-UTF-8 output: {error}")
    if proc.returncode != 0:
        raise GithubError((stderr or stdout).strip()[:DETAIL_MAX]
                          or "gh failed")
    return stdout.strip()


def _loads(text: str, what: str) -> dict | list:
    try:
        return json.loads(text or "{}")
    except json.JSONDecodeError as error:
        raise GithubError(f"{what} is not JSON: {error}")


def repo_visibility(repo: str) -> str:
    """The current visibility of one GitHub repository (``private`` expected)."""

    data = _loads(_gh("repo", "view", repo, "--json", "visibility"), "repo view")
    visibility = str(data.get("visibility") or "").lower()
    if not visibility:
        raise GithubError(f"gh reports no visibility for {repo}")
    return visibility


def find_open_pr(repo: str, head: str, base: str) -> dict | None:
    """The single open PR for one head/base pair, or None.

    More than one match is an ambiguity the caller refuses instead of
    guessing; callers reconcile an existing PR instead of opening a second.
    """

    rows = _loads(_gh("pr", "list", "--repo", repo, "--state", "open",
                      "--head", head, "--base", base, "--json",
                      "url,number,state,headRefName,baseRefName"),
                  "pr list")
    if not isinstance(rows, list):
        raise GithubError("pr list returned no array")
    matches = [row for row in rows
               if isinstance(row, dict) and row.get("headRefName") == head
               and row.get("baseRefName") == base]
    if len(matches) > 1:
        raise GithubError(f"{len(matches)} open PRs for {head} -> {base}")
    return matches[0] if matches else None


def create_pr(repo: str, title: str, body: str, base: str, head: str,
              draft: bool = False) -> dict:
    """Open one PR; the caller reconciles first so this never duplicates."""

    args = ["pr", "create", "--repo", repo, "--title", title,
            "--body-file", "-", "--base", base, "--head", head]
    if draft:
        args.append("--draft")
    out = _gh(*args, input_text=body)
    url = out.strip().splitlines()[-1] if out.strip() else ""
    if not url.startswith("https://"):
        raise GithubError(f"pr create returned no URL: {out[:DETAIL_MAX]}")
    record = read_pr(url)
    record["url"] = url
    return record


def read_pr(url: str) -> dict:
    """Read one PR back by URL: identity, state, branches, SHAs, and text."""

    data = _loads(_gh("pr", "view", url, "--json",
                      "url,number,state,title,body,isDraft,headRefName,"
                      "headRefOid,baseRefName,baseRefOid"), "pr view")
    if not isinstance(data, dict) or not data.get("url"):
        raise GithubError(f"pr view returned no PR: {url}")
    return data


def _require_pr_readback(record: dict, url: str, *, title: str | None = None,
                         body: str | None = None, base: str | None = None,
                         head: str | None = None, draft: bool | None = None,
                         head_oid: str | None = None,
                         base_oid: str | None = None) -> dict:
    """Validate one final PR read against the exact requested metadata."""

    if not isinstance(record, dict):
        raise GithubError(f"PR readback for {url} is not an object")
    if record.get("url") != url:
        raise GithubError(f"PR readback identity is not {url}")
    if str(record.get("state") or "").lower() not in ("open", "opened"):
        raise GithubError(
            f"{url} is {record.get('state') or 'unknown'}, not open")
    for field, wanted in (("headRefName", head), ("baseRefName", base),
                          ("title", title), ("body", body)):
        if wanted is not None and record.get(field) != wanted:
            raise GithubError(f"{url} {field} readback does not match")
    if draft is not None:
        value = record.get("isDraft")
        if not isinstance(value, bool) or value != bool(draft):
            raise GithubError(f"{url} isDraft readback does not match")
    if head_oid is not None \
            and str(record.get("headRefOid") or "").lower() != head_oid.lower():
        raise GithubError(f"{url} head OID is not {head_oid[:12]}")
    if base_oid is not None \
            and str(record.get("baseRefOid") or "").lower() != base_oid.lower():
        raise GithubError(f"{url} base OID is not {base_oid[:12]}")
    return record


def _require_expected_pr_match(current: dict, expected_pr: dict,
                               url: str) -> None:
    """Reject missing or changed PR identity/state before any edit."""

    if not isinstance(expected_pr, dict):
        raise GithubError(f"expected PR snapshot for {url} is not an object")
    if expected_pr.get("url") != url or current.get("url") != url:
        raise GithubError(f"PR snapshot identity changed for {url}")
    expected_number = _positive_int(
        expected_pr.get("number"), "expected PR number")
    current_number = _positive_int(
        current.get("number"), "current PR number")
    if current_number != expected_number:
        raise GithubError(
            f"{url} number changed from {expected_number} to {current_number}")
    if str(expected_pr.get("state") or "").lower() not in ("open", "opened"):
        raise GithubError(f"expected PR snapshot for {url} is not open")
    expected_body = expected_pr.get("body")
    current_body = current.get("body")
    if not isinstance(expected_body, str) or not isinstance(current_body, str):
        raise GithubError(f"{url} body is missing for snapshot verification")
    expected_marker = expected_body.splitlines()[0] if expected_body else ""
    current_marker = current_body.splitlines()[0] if current_body else ""
    if not expected_marker or current_marker != expected_marker:
        raise GithubError(f"{url} first-line marker changed before edit")
    for field in ("headRefName", "baseRefName"):
        expected_val = expected_pr.get(field)
        if not isinstance(expected_val, str) or not expected_val:
            raise GithubError(f"expected PR {field} is missing for {url}")
        if current.get(field) != expected_val:
            raise GithubError(f"{url} {field} changed before edit")
    for field in ("headRefOid", "baseRefOid"):
        expected_oid = expected_pr.get(field)
        current_oid = current.get(field)
        if not isinstance(expected_oid, str) or not expected_oid \
                or not isinstance(current_oid, str) or not current_oid:
            raise GithubError(f"{url} {field} is missing for snapshot check")
        if current_oid.lower() != expected_oid.lower():
            raise GithubError(f"{url} {field} changed before edit")


def update_pr(repo: str, url: str, *, title: str | None = None,
              body: str | None = None, base: str | None = None,
              head: str | None = None, draft: bool | None = None,
              head_oid: str | None = None,
              base_oid: str | None = None,
              expected_pr: dict | None = None) -> dict:
    """Update PR metadata/draft/base and return the readback record.

    GitHub does not support changing a PR's head branch in place; a renamed
    head refuses explicitly instead of silently leaving the PR on the wrong
    branch.  ``head_oid``/``base_oid`` are readback expectations owned by the
    caller; branch refs are pushed by the caller before this call.  The single
    final read must confirm the open PR identity, branches, both OIDs, and
    exact title/body/draft state; the same validated record is returned.
    """

    current = read_pr(url)
    if expected_pr is not None:
        try:
            _require_pr_readback(current, url)
            _require_expected_pr_match(current, expected_pr, url)
        except GithubError as error:
            raise PrIdentityConflict(str(error)) from error
    else:
        _require_pr_readback(current, url)
    if head is not None and head != current.get("headRefName"):
        raise GithubError(
            "GitHub cannot change a PR head branch in place; "
            "open a new mirror PR for the renamed feature branch")
    if base is not None and base != current.get("baseRefName"):
        _gh("pr", "edit", url, "--repo", repo, "--base", base)
    if title is not None and title != current.get("title"):
        _gh("pr", "edit", url, "--repo", repo, "--title", title)
    if body is not None and body != current.get("body"):
        _gh("pr", "edit", url, "--repo", repo, "--body-file", "-",
            input_text=body)
    if draft is not None and bool(draft) != bool(current.get("isDraft")):
        if draft:
            _gh("pr", "ready", url, "--undo")
        else:
            _gh("pr", "ready", url)
    record = read_pr(url)
    if current.get("number") is not None \
            and record.get("number") != current.get("number"):
        raise GithubError(f"{url} readback number does not match")
    return _require_pr_readback(
        record, url, title=title, body=body, base=base, head=head,
        draft=draft, head_oid=head_oid, base_oid=base_oid)


def _positive_int(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GithubError(f"{what} is not a positive integer: {value!r}")
    return value


def _comment_record(row: dict) -> dict:
    if not isinstance(row, dict):
        raise GithubError("comment record is not an object")
    comment_id = _positive_int(row.get("id"), "comment id")
    parent = row.get("in_reply_to_id")
    if parent is not None:
        parent = _positive_int(parent, "comment in_reply_to_id")
    root = parent or comment_id
    user = row.get("user")
    if user is not None and not isinstance(user, dict):
        raise GithubError("comment user is not an object")
    pos = row.get("position")
    pos_dict = pos if isinstance(pos, dict) else {}
    original_line = row.get("original_line")
    if original_line is None:
        original_line = pos_dict.get("original_line")
    original_position = row.get("original_position")
    if original_position is None:
        original_position = pos_dict.get("original_position")
    original_commit_id = row.get("original_commit_id")
    if original_commit_id is None:
        original_commit_id = pos_dict.get("original_commit_id")
    return {
        "id": comment_id, "comment_id": comment_id,
        "thread_id": f"gh-thread-{root}",
        "body": str(row.get("body") or ""),
        "path": row.get("path"), "line": row.get("line") or row.get("original_line"),
        "original_line": original_line,
        "original_position": original_position,
        "side": row.get("side") or pos_dict.get("side"),
        "commit_id": row.get("commit_id"),
        "original_commit_id": original_commit_id,
        "outdated": bool(row.get("outdated") or pos_dict.get("outdated")),
        "hidden": False, "node_id": row.get("node_id"),
        "author": (user or {}).get("login"),
        "in_reply_to_id": parent,
    }


def _flatten_pages(value, what: str = "paginated response") -> list[dict]:
    if not isinstance(value, list):
        raise GithubError(f"{what} is not an array of pages")
    out: list[dict] = []
    for page in value:
        if not isinstance(page, list):
            raise GithubError(f"{what} contains a non-array page")
        for row in page:
            if not isinstance(row, dict):
                raise GithubError(f"{what} contains a non-object comment record")
            out.append(row)
    return out


def _slurped_pages(text: str, what: str) -> list[dict]:
    if not isinstance(text, str) or not text.strip():
        raise GithubError(f"{what} returned empty output")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise GithubError(f"{what} is not JSON: {error}")
    if not isinstance(value, list):
        raise GithubError(f"{what} is not an array of pages")
    if not value:
        raise GithubError(f"{what} returned no pages")
    return _flatten_pages(value, what)


def list_pr_comments(repo: str, pr_number: int) -> list[dict]:
    """All PR review/issue comments visible to the mirror, in stable order."""

    review = _slurped_pages(_gh(
        "api", "--paginate", "--slurp",
        f"repos/{repo}/pulls/{int(pr_number)}/comments"), "pr comments")
    rows = []
    for row in review:
        record = _comment_record(row)
        record["is_review"] = True
        rows.append(record)
    issue = _slurped_pages(_gh(
        "api", "--paginate", "--slurp",
        f"repos/{repo}/issues/{int(pr_number)}/comments"), "issue comments")
    for row in issue:
        record = _comment_record(row)
        record["is_review"] = False
        record["thread_id"] = f"issue-thread-{record['id']}"
        rows.append(record)
    rows.sort(key=lambda item: item["id"])
    return rows


def _api_payload(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def create_discussion_comment(repo: str, pr_number: int, body: str, *,
                              path: str | None = None, line: int | None = None,
                              commit_id: str | None = None,
                              outdated: bool = False,
                              side: str = "RIGHT") -> dict:
    """Create a mirrored discussion root; returns ``thread_id``/``comment_id``."""

    if path and line:
        side_value = str(side or "RIGHT").upper()
        if side_value not in ("LEFT", "RIGHT"):
            raise GithubError(f"unsupported review comment side: {side}")
        payload = {"body": body, "path": path, "line": int(line),
                   "side": side_value}
        if commit_id:
            payload["commit_id"] = commit_id
        data = _loads(_gh(
            "api", "--method", "POST",
            f"repos/{repo}/pulls/{int(pr_number)}/comments",
            "--input", "-", input_text=_api_payload(payload)),
            "create review comment")
        record = _comment_record(data)
        record["thread_id"] = f"gh-thread-{record['id']}"
        record["is_review"] = True
        return record
    payload = {"body": body}
    data = _loads(_gh(
        "api", "--method", "POST",
        f"repos/{repo}/issues/{int(pr_number)}/comments",
        "--input", "-", input_text=_api_payload(payload)), "create issue comment")
    record = _comment_record(data)
    record["thread_id"] = f"issue-thread-{record['id']}"
    record["is_review"] = False
    return record


def reply_to_discussion_comment(repo: str, pr_number: int, thread_id: str,
                                parent_comment_id: int, body: str) -> dict:
    """Add a reply inside the existing GitHub thread."""

    if str(thread_id).startswith("gh-thread-"):
        payload = {"body": body, "in_reply_to": int(parent_comment_id)}
        data = _loads(_gh(
            "api", "--method", "POST",
            f"repos/{repo}/pulls/{int(pr_number)}/comments",
            "--input", "-", input_text=_api_payload(payload)),
            "create review reply")
        record = _comment_record(data)
        record["thread_id"] = str(thread_id)
        record["is_review"] = True
        return record
    payload = {"body": body}
    data = _loads(_gh(
        "api", "--method", "POST",
        f"repos/{repo}/issues/{int(pr_number)}/comments",
        "--input", "-", input_text=_api_payload(payload)), "create issue reply")
    record = _comment_record(data)
    record["thread_id"] = str(thread_id)
    record["is_review"] = False
    return record


_THREAD_PREFIXES = ("gh-thread-", "issue-thread-")


def _thread_type(value: object) -> str | None:
    text = str(value or "")
    for prefix in _THREAD_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix):
            return prefix
    return None


def _mutation_comment(repo: str, pr_number: int, comment_id: int,
                      thread_id: str | None) -> dict:
    """Resolve one comment by numeric ID plus GitHub thread type.

    GitHub review and issue comment IDs live in separate namespaces and may
    collide.  A supplied ``thread_id`` selects the expected ``gh-thread-`` or
    ``issue-thread-`` namespace; only the type prefix is matched so issue
    replies (which keep their parent thread ID in the map) still resolve by
    their own numeric comment ID.  Missing or ambiguous identities fail closed
    before any mutation.
    """

    expected = None
    if thread_id is not None:
        expected = _thread_type(thread_id)
        if expected is None:
            raise GithubError(
                f"invalid thread identity for PR comment {comment_id}: "
                f"{thread_id!r}")
    candidates = []
    for row in list_pr_comments(repo, pr_number):
        try:
            row_id = int(row["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if row_id != int(comment_id):
            continue
        row_type = _thread_type(row.get("thread_id"))
        if row_type is None:
            continue
        if expected is not None and row_type != expected:
            continue
        candidates.append(row)
    if not candidates:
        qualifier = f" in {expected}" if expected else ""
        raise GithubError(f"PR comment {comment_id}{qualifier} is missing")
    if len(candidates) > 1:
        raise GithubError(
            f"PR comment {comment_id} identity is ambiguous "
            f"({len(candidates)} matches)")
    return candidates[0]


def update_discussion_comment(repo: str, pr_number: int, comment_id: int,
                              body: str, *, thread_id: str | None = None,
                              path: str | None = None,
                              line: int | None = None,
                              commit_id: str | None = None,
                              outdated: bool = False) -> dict:
    """Update the text/binding of one mirrored comment copy."""

    current = _mutation_comment(repo, pr_number, comment_id, thread_id)
    endpoint = (f"repos/{repo}/pulls/comments/{int(comment_id)}"
                if current.get("is_review")
                else f"repos/{repo}/issues/comments/{int(comment_id)}")
    data = _loads(_gh("api", "--method", "PATCH", endpoint,
                      "--input", "-", input_text=_api_payload({"body": body})),
                  "update comment")
    record = _comment_record(data)
    record["thread_id"] = (str(thread_id) if thread_id is not None
                           else current["thread_id"])
    record["is_review"] = current.get("is_review", False)
    if current.get("is_review"):
        record["path"] = path if path is not None else current.get("path")
        record["line"] = line if line is not None else current.get("line")
        record["commit_id"] = commit_id or current.get("commit_id")
        record["outdated"] = bool(outdated)
        for field in ("original_line", "original_position",
                      "original_commit_id"):
            if record.get(field) is None:
                record[field] = current.get(field)
    return record


def delete_discussion_comment(repo: str, pr_number: int,
                              comment_id: int, *,
                              thread_id: str | None = None) -> None:
    """Delete one mirrored copy; never a foreign/unmapped comment."""

    current = _mutation_comment(repo, pr_number, comment_id, thread_id)
    endpoint = (f"repos/{repo}/pulls/comments/{int(comment_id)}"
                if current.get("is_review")
                else f"repos/{repo}/issues/comments/{int(comment_id)}")
    _gh("api", "--method", "DELETE", endpoint)


def hide_discussion_comment(repo: str, pr_number: int, comment_id: int,
                            hidden: bool = True, *,
                            thread_id: str | None = None) -> dict:
    """Minimize/unminimize a mirrored copy without deleting discussion history."""

    current = _mutation_comment(repo, pr_number, comment_id, thread_id)
    node_id = current.get("node_id")
    if not node_id:
        raise GithubError(f"PR comment {comment_id} has no GraphQL node id")
    mutation = ("mutation($id:ID!){minimizeComment(input:{subjectId:$id,"
                "classifier:OUTDATED}){minimizedComment{isMinimized}}}"
                if hidden else
                "mutation($id:ID!){unminimizeComment(input:{subjectId:$id})"
                "{unminimizedComment{isMinimized}}}")
    _loads(_gh("api", "graphql", "-f", f"query={mutation}",
               "-f", f"id={node_id}"), "minimize comment")
    record = dict(current)
    if thread_id is not None:
        record["thread_id"] = str(thread_id)
    record["hidden"] = bool(hidden)
    return record


def mirror_refs(repo_dir: Path, remote: str = "origin") -> dict:
    """Locally observed remote heads: the readback's independent ref check."""

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-remote", "--heads", remote],
        capture_output=True, text=True, encoding="utf-8", errors="strict",
        check=False, env=env)
    if proc.returncode != 0:
        raise GithubError((proc.stderr or proc.stdout).strip()[:DETAIL_MAX])
    refs: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            refs[parts[1][len("refs/heads/"):]] = parts[0].lower()
    return refs
