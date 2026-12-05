"""Read-only GitHub-side adapter: PR identity, state, and patch bytes.

GitHub is read with the operator's `gh` context on Dell. The GitLab side
lives in `readers_gitlab.py` (the `t-gitlab` CLI context stays on Lenovo);
neither module talks to a remote directly.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

from . import diffnorm
from .errors import EXIT_BLOCKED, EXIT_UNKNOWN, TGitError
from .proc import DETAIL_MAX, Runner, last_json_object

_GH_URL = re.compile(r"^/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/pull/(?P<number>[1-9][0-9]*)/?$")
_GITLAB_MARKER = "/-/merge_requests/"


def parse_github_url(url: str) -> dict[str, Any]:
    text = (url or "").strip()
    if not text:
        raise TGitError("github-url-empty", "--github-pr names no pull request")
    try:
        parts = urlsplit(text)
    except ValueError as error:
        raise TGitError("github-url-invalid", str(error)[:DETAIL_MAX])
    if parts.scheme != "https":
        raise TGitError("github-url-invalid", "GitHub PR URL must use https")
    if parts.username or parts.password:
        raise TGitError("github-url-credentials",
                        "GitHub PR URL must not carry credentials; `gh` owns auth")
    if not parts.hostname:
        raise TGitError("github-url-invalid", "GitHub PR URL has no host")
    match = _GH_URL.match(parts.path.rstrip("/"))
    if match is None:
        raise TGitError("github-url-invalid",
                        "expected https://<host>/<owner>/<repo>/pull/<number>")
    repo = f"{match.group('owner')}/{match.group('repo')}"
    number = int(match.group("number"))
    return {
        "host": parts.hostname.lower(),
        "repo": repo,
        "number": number,
        "url": f"https://{parts.hostname.lower()}/{repo}/pull/{number}",
    }


def parse_gitlab_url(url: str) -> dict[str, Any]:
    text = (url or "").strip()
    if not text:
        raise TGitError("gitlab-url-empty", "--gitlab-mr names no merge request")
    try:
        parts = urlsplit(text)
    except ValueError as error:
        raise TGitError("gitlab-url-invalid", str(error)[:DETAIL_MAX])
    if parts.scheme != "https" or parts.username or parts.password:
        raise TGitError("gitlab-url-invalid",
                        "GitLab MR URL must be https without credentials")
    path = parts.path.rstrip("/")
    head, sep, tail = path.partition(_GITLAB_MARKER)
    if not sep or not head or not parts.hostname:
        raise TGitError("gitlab-url-invalid",
                        "expected https://<host>/<group/project>/-/merge_requests/<iid>")
    project = head.strip("/")
    if not project or "//" in project or ".." in project.split("/"):
        raise TGitError("gitlab-url-invalid", "GitLab project path is not usable")
    if not re.fullmatch(r"[1-9][0-9]*", tail):
        raise TGitError("gitlab-url-invalid", "GitLab MR IID must be a positive integer")
    host = parts.hostname.lower()
    return {"host": host, "project": project, "iid": int(tail),
            "url": f"https://{host}/{project}/-/merge_requests/{int(tail)}"}


def _call(runner: Runner, argv: Sequence[str], what: str) -> tuple[int, dict]:
    try:
        code, out, err = runner(argv)
    except OSError as error:
        raise TGitError("reader-unavailable", f"{what} could not start: {error}",
                        exit_code=EXIT_UNKNOWN,
                        hint="Install the authenticated client on its owning host.") from error
    payload = last_json_object(out)
    if payload is None:
        raise TGitError("reader-no-result", f"{what} returned no JSON (exit {code})",
                        exit_code=EXIT_UNKNOWN,
                        details={"exit": code, "detail": (err or out).strip()[:DETAIL_MAX]})
    return code, payload


def _gh(runner: Runner, args: Sequence[str], what: str) -> str:
    try:
        code, out, err = runner(["gh", *args])
    except OSError as error:
        raise TGitError("github-unavailable", f"gh could not start: {error}",
                        exit_code=EXIT_UNKNOWN,
                        hint="Install and authenticate the GitHub CLI on Dell.") from error
    if code != 0:
        raise TGitError("github-refused", f"{what} refused (exit {code})",
                        exit_code=EXIT_BLOCKED,
                        details={"detail": (err or out).strip()[:DETAIL_MAX]})
    return out


def _gh_bytes(runner: Runner, args: Sequence[str], what: str) -> str:
    """The patch as the subprocess emitted it, byte-faithful.

    Line endings inside added content are significant patch bytes. Text mode
    applies universal newlines, so a CRLF hunk would compare equal to an LF
    hunk after transport; this protocol keeps the subprocess bytes and decodes
    them strictly. A runner that cannot preserve bytes proves nothing: the
    caller marks the patch evidence unavailable instead of comparing
    newline-normalized text.
    """

    raw = getattr(runner, "raw", None)
    if raw is None:
        raise TGitError("github-patch-bytes-unavailable",
                        f"{what} runner cannot preserve patch bytes",
                        exit_code=EXIT_UNKNOWN,
                        hint="Provide a runner whose raw protocol returns the "
                             "subprocess bytes unchanged.")
    try:
        code, out, err = raw(["gh", *args])
    except OSError as error:
        raise TGitError("github-unavailable", f"gh could not start: {error}",
                        exit_code=EXIT_UNKNOWN,
                        hint="Install and authenticate the GitHub CLI on Dell.") from error
    if code != 0:
        raise TGitError("github-refused", f"{what} refused (exit {code})",
                        exit_code=EXIT_BLOCKED,
                        details={"detail": (err or out or b"").decode(
                            "utf-8", errors="replace").strip()[:DETAIL_MAX]})
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError as error:
        raise TGitError("github-diff-unreadable",
                        f"{what} returned non-UTF-8 patch bytes",
                        exit_code=EXIT_UNKNOWN,
                        details={"detail": str(error)[:DETAIL_MAX]}) from error


_FAILED_CONCLUSIONS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT",
                       "ACTION_REQUIRED", "STARTUP_FAILURE"}
_GOOD_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_PENDING_STATES = {"PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "EXPECTED",
                   "REQUESTED", "STALE"}
_COMPLETED_STATES = {"COMPLETED", "SUCCESS", "NEUTRAL", "SKIPPED", ""}


def _rollup(checks: Any) -> dict[str, Any]:
    rows = [row for row in (checks or []) if isinstance(row, dict)]
    if not rows:
        return {"state": "none", "checks": 0, "failed": []}
    failed: list[str] = []
    pending = False
    unknown = False
    for row in rows:
        name = str(row.get("name") or row.get("context") or "check")
        status = str(row.get("status") or row.get("state") or "").upper()
        conclusion = str(row.get("conclusion") or "").upper()
        effective = conclusion or status
        if effective in _FAILED_CONCLUSIONS:
            failed.append(name)
        elif effective in _PENDING_STATES:
            pending = True
        elif status in _PENDING_STATES:
            pending = True
        elif effective in _GOOD_CONCLUSIONS and status in _COMPLETED_STATES:
            continue
        elif effective in _GOOD_CONCLUSIONS and status == "":
            continue
        else:
            unknown = True
    if failed:
        state = "failed"
    elif pending:
        state = "pending"
    elif not unknown:
        state = "success"
    else:
        state = "unknown"
    return {"state": state, "checks": len(rows), "failed": failed}


def verify_github_repo(host: str, repo: str, runner: Runner) -> dict[str, Any]:
    """Prove the mapped repository on the owning gh configuration's host.

    The mirror route passes ``owner/repo`` without a host prefix, so `gh`
    resolves the repository against its own configured host context. This
    comparison uses the same invocation and binds the returned canonical URL
    to the requested host: the owning configuration â€” not the caller's URL and
    not the agreement of responses served for that URL â€” decides where the
    private mirror lives. The repository must also be private and name exactly
    the mapped owner/repo.
    """

    code, data = _call(
        runner,
        ["gh", "repo", "view", repo, "--json",
         "url,visibility,nameWithOwner"],
        "gh repo view")
    if code != 0:
        raise TGitError("github-repo-unreadable",
                        f"gh repo view could not read {repo}",
                        exit_code=EXIT_BLOCKED)
    visibility = str(data.get("visibility") or "").lower()
    if visibility != "private":
        raise TGitError(
            "pairing-not-private",
            f"{repo} is {visibility or 'unknown'}, not private",
            exit_code=EXIT_BLOCKED,
            hint="Pair only the configured private mirror repository.")
    returned = str(data.get("url") or "")
    try:
        parts = urlsplit(returned)
    except ValueError as error:
        raise TGitError("github-repo-mismatch", "gh repo view returned no URL",
                        exit_code=EXIT_BLOCKED,
                        details={"detail": str(error)[:DETAIL_MAX]}) from error
    path = [item for item in parts.path.strip("/").split("/") if item]
    got_repo = "/".join(path[-2:]) if len(path) >= 2 else ""
    canonical_host = (parts.hostname or "").lower()
    if not canonical_host:
        raise TGitError(
            "github-repo-mismatch",
            f"gh repo view returned {returned or 'no URL'}, not {host}/{repo}",
            exit_code=EXIT_BLOCKED,
            hint="The mapped mirror must resolve on the same private host.")
    if canonical_host != host:
        raise TGitError(
            "github-repo-mismatch",
            f"gh's configured mirror host is {canonical_host}, not {host}",
            exit_code=EXIT_BLOCKED,
            hint="Pass the PR that lives on the mirror host gh itself "
                 "resolves for this owner/repo.")
    if got_repo.lower() != repo.lower():
        raise TGitError(
            "github-repo-mismatch",
            f"gh repo view returned {returned or 'no URL'}, not {host}/{repo}",
            exit_code=EXIT_BLOCKED,
            hint="The mapped mirror must resolve on the same private host.")
    name = str(data.get("nameWithOwner") or got_repo)
    if name.lower() != repo.lower():
        raise TGitError("github-repo-mismatch",
                        f"gh reports canonical repository {name}, not {repo}",
                        exit_code=EXIT_BLOCKED)
    return {"host": canonical_host, "repo": repo, "visibility": visibility,
            "url": returned, "canonical": "private-mirror-repository"}


def _same_github_ident(got: dict[str, Any], want: dict[str, Any]) -> bool:
    return (got["host"] == want["host"]
            and got["repo"].lower() == want["repo"].lower()
            and int(got["number"]) == int(want["number"]))


def read_github_pr(pr_url: str, runner: Runner) -> dict[str, Any]:
    ident = parse_github_url(pr_url)
    fields = ("url,number,state,isDraft,title,headRefName,headRefOid,"
              "baseRefName,baseRefOid,commits,statusCheckRollup,mergeStateStatus")
    code, data = _call(runner, ["gh", "pr", "view", pr_url, "--json", fields], "gh pr view")
    if code != 0 or not data.get("url"):
        raise TGitError("github-pr-unreadable", "gh pr view returned no PR",
                        exit_code=EXIT_BLOCKED)
    try:
        returned = parse_github_url(str(data.get("url") or ""))
    except TGitError as error:
        raise TGitError("github-pr-mismatch",
                        "gh pr view returned no usable PR identity",
                        exit_code=EXIT_BLOCKED,
                        details={"detail": error.message[:DETAIL_MAX]}) from error
    if not _same_github_ident(returned, ident):
        raise TGitError(
            "github-pr-mismatch",
            f"gh returned {returned['host']}/{returned['repo']}#"
            f"{returned['number']}, not the requested "
            f"{ident['host']}/{ident['repo']}#{ident['number']}",
            exit_code=EXIT_BLOCKED,
            hint="Pass the PR that belongs to the configured private mirror host/repo.")
    commits = []
    for row in data.get("commits") or []:
        if isinstance(row, dict) and row.get("oid"):
            commits.append({"sha": str(row["oid"]).lower(),
                            "subject": str(row.get("messageHeadline") or "")})
    head_sha = str(data.get("headRefOid") or "").lower()
    base_sha = str(data.get("baseRefOid") or "").lower()
    patch: dict[str, Any] = {"evidence": "unavailable", "reason": None,
                             "files": None, "normalized": None}
    try:
        diff_text = _gh_bytes(runner, ["pr", "diff", pr_url], "gh pr diff")
    except TGitError as error:
        patch["reason"] = error.code
    else:
        # `gh pr diff` reads a moving URL: re-read the same PR after the diff
        # and only accept the bytes if both observed revisions are unchanged.
        try:
            after_raw = _gh(runner, ["pr", "view", pr_url, "--json", fields],
                            "gh pr view (revision pin)")
        except TGitError:
            after_raw = ""
        after = last_json_object(after_raw) if after_raw else None
        if not isinstance(after, dict):
            patch["reason"] = "github-revision-unverified"
        elif (str(after.get("headRefOid") or "").lower() != head_sha
              or str(after.get("baseRefOid") or "").lower() != base_sha):
            patch["reason"] = "github-head-drift"
        else:
            files = diffnorm.split_unified(diff_text)
            normalized = diffnorm.normalize(files)
            if normalized.get("problems"):
                patch["reason"] = "github-diff-unparsed"
            else:
                patch = {"evidence": "github-diff", "reason": None,
                         "files": files, "normalized": normalized}
    state = str(data.get("state") or "")
    return {
        "identity": {**ident, "number": int(data.get("number") or ident["number"])},
        "title": str(data.get("title") or ""),
        "state": state,
        "draft": bool(data.get("isDraft")),
        "ready": state.upper() == "OPEN" and not bool(data.get("isDraft")),
        "sourceRef": str(data.get("headRefName") or ""),
        "targetRef": str(data.get("baseRefName") or ""),
        "headSha": head_sha,
        "baseSha": base_sha,
        "commits": {"evidence": "github-api", "reason": None,
                    "count": len(commits), "order": commits},
        "ci": _rollup(data.get("statusCheckRollup")),
        "mergeStateStatus": data.get("mergeStateStatus"),
        "patch": patch,
    }
