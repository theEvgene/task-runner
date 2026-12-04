"""Read-only adapters for the two authenticated sides.

GitHub is read with the operator's `gh` context on Dell. GitLab is read by
reusing the existing `t-gitlab` CLI, so the corporate `dp glab` context stays
on Lenovo and this module never talks to either remote directly.
"""

from __future__ import annotations

import json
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


def _rollup(checks: Any) -> dict[str, Any]:
    rows = [row for row in (checks or []) if isinstance(row, dict)]
    states = {str(row.get("state") or row.get("status") or "").upper() for row in rows}
    if not rows:
        return {"state": "none", "checks": 0, "failed": []}
    failed = [str(row.get("name") or row.get("context") or "check")
              for row in rows
              if str(row.get("conclusion") or row.get("state") or "").upper()
              in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED")]
    if failed:
        state = "failed"
    elif any(item in ("PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "EXPECTED") for item in states):
        state = "pending"
    elif states <= {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        state = "success"
    else:
        state = "unknown"
    return {"state": state, "checks": len(rows), "failed": failed}


def read_github_pr(pr_url: str, runner: Runner) -> dict[str, Any]:
    ident = parse_github_url(pr_url)
    fields = ("url,number,state,isDraft,title,headRefName,headRefOid,"
              "baseRefName,baseRefOid,commits,statusCheckRollup,mergeStateStatus")
    code, data = _call(runner, ["gh", "pr", "view", pr_url, "--json", fields], "gh pr view")
    if code != 0 or not data.get("url"):
        raise TGitError("github-pr-unreadable", "gh pr view returned no PR",
                        exit_code=EXIT_BLOCKED)
    commits = []
    for row in data.get("commits") or []:
        if isinstance(row, dict) and row.get("oid"):
            commits.append({"sha": str(row["oid"]).lower(),
                            "subject": str(row.get("messageHeadline") or "")})
    patch: dict[str, Any] = {"evidence": "unavailable", "reason": None,
                             "files": None, "normalized": None}
    try:
        diff_text = _gh(runner, ["pr", "diff", pr_url], "gh pr diff")
    except TGitError as error:
        patch["reason"] = error.code
    else:
        files = diffnorm.split_unified(diff_text)
        patch = {"evidence": "github-diff", "reason": None, "files": files,
                 "normalized": diffnorm.normalize(files)}
    state = str(data.get("state") or "")
    return {
        "identity": {**ident, "number": int(data.get("number") or ident["number"])},
        "title": str(data.get("title") or ""),
        "state": state,
        "draft": bool(data.get("isDraft")),
        "ready": state.upper() == "OPEN" and not bool(data.get("isDraft")),
        "sourceRef": str(data.get("headRefName") or ""),
        "targetRef": str(data.get("baseRefName") or ""),
        "headSha": str(data.get("headRefOid") or "").lower(),
        "baseSha": str(data.get("baseRefOid") or "").lower(),
        "commits": {"evidence": "github-api", "reason": None,
                    "count": len(commits), "order": commits},
        "ci": _rollup(data.get("statusCheckRollup")),
        "mergeStateStatus": data.get("mergeStateStatus"),
        "patch": patch,
    }


def _gitlab_argv(scripts_dir: Path, command: str, extra: Sequence[str],
                 common: Sequence[str]) -> list[str]:
    import sys
    return [sys.executable, str(scripts_dir / "t-gitlab.py"), command,
            *extra, *common]


def _read_chunks(runner: Runner, scripts_dir: Path, handle: str, total: int,
                 common: Sequence[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index in range(1, min(total, 100) + 1):
        code, chunk = _call(
            runner,
            _gitlab_argv(scripts_dir, "read-chunk",
                         ["--handle", handle, "--chunk", str(index)], common),
            f"t-gitlab read-chunk {index}")
        if code != 0:
            raise TGitError("gitlab-chunk-unreadable", f"diff chunk {index} unreadable",
                            exit_code=EXIT_BLOCKED)
        data = chunk.get("data")
        if isinstance(data, list):
            items.extend(item for item in data if isinstance(item, dict))
        if not chunk.get("has_more"):
            break
    return items


def _git_commits(runner: Runner, repo: Path, base: str, head: str) -> dict[str, Any]:
    if not base or not head:
        return {"evidence": "unavailable", "reason": "missing-sha",
                "count": None, "order": []}
    code, out, _ = runner(["git", "-C", str(repo), "rev-list", "--reverse", f"{base}..{head}"])
    if code != 0:
        return {"evidence": "unavailable", "reason": "commit-objects-not-local",
                "count": None, "order": []}
    shas = [line.strip().lower() for line in out.splitlines() if line.strip()]
    code, subjects, _ = runner(
        ["git", "-C", str(repo), "log", "--reverse", "--format=%s", f"{base}..{head}"])
    subject_rows = subjects.splitlines() if code == 0 else [""] * len(shas)
    order = [{"sha": sha, "subject": subject_rows[i] if i < len(subject_rows) else ""}
             for i, sha in enumerate(shas)]
    return {"evidence": "local-git", "reason": None, "count": len(order), "order": order}


def read_gitlab_mr(mr_url: str, runner: Runner, *, scripts_dir: Path,
                   common: Sequence[str] = (), repo: Path | None = None) -> dict[str, Any]:
    ident = parse_gitlab_url(mr_url)
    code, overview = _call(runner, _gitlab_argv(scripts_dir, "overview", ["--url", mr_url], common),
                           "t-gitlab overview")
    if code not in (0, 6) or not isinstance(overview.get("mr"), dict):
        raise TGitError("gitlab-mr-unreadable", "t-gitlab overview returned no MR",
                        exit_code=EXIT_BLOCKED, details={"exit": code})
    mr = overview["mr"]
    head = str(mr.get("sha") or "").lower()
    dcode, diff = _call(runner, _gitlab_argv(scripts_dir, "diff", ["--url", mr_url], common),
                        "t-gitlab diff")
    refs = diff.get("diff_refs") if isinstance(diff.get("diff_refs"), dict) else {}
    base = str(refs.get("base_sha") or "").lower()
    start = str(refs.get("start_sha") or "").lower()
    diff_head = str(diff.get("sha") or refs.get("head_sha") or "").lower()
    if head and diff_head and diff_head != head:
        head = ""  # revision drifted between the two reads; prove nothing
    patch: dict[str, Any] = {"evidence": "unavailable", "reason": None,
                             "files": None, "normalized": None}
    chunks = diff.get("chunks") if isinstance(diff.get("chunks"), dict) else {}
    if dcode in (0, 6) and refs and chunks:
        total = int(chunks.get("total_chunks") or 0)
        if total > 100:
            patch["reason"] = "diff-too-large-to-prove"
        try:
            raw = (_read_chunks(runner, scripts_dir, str(chunks.get("handle")), total, common)
                   if 0 < total <= 100 else [])
        except TGitError as error:
            patch["reason"] = error.code
        else:
            if raw or not total:
                files = diffnorm.gitlab_files(raw)
                patch = {"evidence": "gitlab-diff", "reason": patch["reason"],
                         "files": files, "normalized": diffnorm.normalize(files)}
    else:
        patch["reason"] = "diff-incomplete"
    commits = (_git_commits(runner, repo, base, head) if repo is not None
               else {"evidence": "unavailable", "reason": "no-local-repository",
                     "count": None, "order": []})
    pipeline = overview.get("pipeline") if isinstance(overview.get("pipeline"), dict) else None
    if pipeline is None:
        ci = {"state": "none", "pipelineId": None, "sha": None}
    elif pipeline.get("sha") and str(pipeline["sha"]).lower() != head:
        ci = {"state": "stale", "pipelineId": pipeline.get("id"),
              "sha": pipeline.get("sha"), "reason": "pipeline-sha-mismatch"}
    else:
        ci = {"state": str(pipeline.get("status") or "unknown"),
              "pipelineId": pipeline.get("id"), "sha": pipeline.get("sha"),
              "failedJobIds": pipeline.get("failed_job_ids") or []}
    state = str(mr.get("state") or "")
    return {
        "identity": ident,
        "title": str(mr.get("title") or ""),
        "state": state,
        "draft": bool(mr.get("draft")),
        "ready": state == "opened" and not bool(mr.get("draft")),
        "sourceRef": str(mr.get("source_branch") or ""),
        "targetRef": str(mr.get("target_branch") or ""),
        "headSha": head,
        "baseSha": base,
        "startSha": start,
        "commits": commits,
        "ci": ci,
        "patch": patch,
    }
