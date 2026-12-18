"""GitLab-side MR reader: overview, pinned diff, and provenance-bound chunks.

GitLab is read by reusing the existing `t-gitlab` CLI, so the corporate
`dp glab` context stays on Lenovo and this module never talks to the remote
directly. Split from `readers.py` (the GitHub side) to keep each reader
module within the repository's file-token guard.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from . import diffnorm
from .errors import EXIT_BLOCKED, TGitError
from .readers import DETAIL_MAX, Runner, _call, parse_gitlab_url


def _gitlab_argv(scripts_dir: Path, command: str, extra: Sequence[str],
                 common: Sequence[str]) -> list[str]:
    import sys
    return [sys.executable, str(scripts_dir / "t-gitlab.py"), command,
            *extra, *common]


def _read_chunks(runner: Runner, scripts_dir: Path, common: Sequence[str],
                 *, handle: str, total: int, expect: dict[str, Any]) -> list[dict[str, Any]]:
    """Read every advertised chunk bound to the pinned diff identity.

    The real ``t-gitlab read-chunk`` schema names the handle, the chunk index,
    the advertised total, and a metadata block recorded when the diff was
    written (``mr_url``, ``sha``, ``diff_refs``, ``pinned``). A payload whose
    metadata disagrees with the diff this run read was recorded for another
    revision: it is not this MR's patch evidence and the whole side becomes
    ``unavailable`` instead of patch-equivalent.
    """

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

        def unbound(reason: str, detail: str) -> TGitError:
            return TGitError("gitlab-chunk-unbound",
                             f"diff chunk {index} does not belong to this revision: {reason}",
                             exit_code=EXIT_BLOCKED,
                             details={"detail": detail[:DETAIL_MAX]})

        if str(chunk.get("handle") or "") != handle:
            raise unbound("handle", str(chunk.get("handle")))
        if str(chunk.get("kind") or "") != "diff":
            raise unbound("kind", str(chunk.get("kind")))
        if chunk.get("chunk") != index:
            raise unbound("index", str(chunk.get("chunk")))
        if chunk.get("total_chunks") != total:
            raise unbound("total_chunks", str(chunk.get("total_chunks")))
        metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
        if str(metadata.get("mr_url") or "") != expect["mr_url"]:
            raise unbound("mr_url", str(metadata.get("mr_url")))
        if str(metadata.get("sha") or "").lower() != expect["sha"]:
            raise unbound("sha", str(metadata.get("sha")))
        if metadata.get("pinned") is not True:
            raise unbound("pinned", str(metadata.get("pinned")))
        refs = metadata.get("diff_refs") if isinstance(metadata.get("diff_refs"), dict) else {}
        for name in ("base_sha", "start_sha", "head_sha"):
            if str(refs.get(name) or "").lower() != expect[name]:
                raise unbound(name, str(refs.get(name)))
        data = chunk.get("data")
        if isinstance(data, list):
            items.extend(item for item in data if isinstance(item, dict))
        if not chunk.get("has_more"):
            if index < total:
                raise unbound("advertised-total", f"chunk {index} ends before {total}")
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


def gitlab_ci_from_overview(overview: dict[str, Any], head: str, *,
                            exit_code: int = 0) -> dict[str, Any]:
    """Normalize pinned CI evidence from one GitLab overview payload.

    Incomplete or unpinned overview evidence never proves a clean pipeline
    (including its absence); the caller receives an explicit blocking state.
    """

    pipeline_present = "pipeline" in overview
    raw_pipeline = overview.get("pipeline")
    pipeline = raw_pipeline if isinstance(raw_pipeline, dict) else None
    completeness = (overview.get("completeness")
                    if isinstance(overview.get("completeness"), dict) else None)
    comprehensive = completeness is not None and completeness.get("comprehensive") is True
    pinned = completeness is not None and completeness.get("pinned") is True
    reasons = completeness.get("reasons") if isinstance(
        completeness, dict) and isinstance(completeness.get("reasons"), list) else []
    pipeline_valid = pipeline_present and (raw_pipeline is None or pipeline is not None)
    base: dict[str, Any] = {
        "pipelineId": pipeline.get("id") if pipeline is not None else None,
        "sha": pipeline.get("sha") if pipeline is not None else None,
        "complete": comprehensive,
        "pinned": pinned,
    }
    if exit_code != 0 or overview.get("ok") is False \
            or not comprehensive or not pinned or not pipeline_valid:
        if not comprehensive:
            reason = "overview-incomplete"
        elif not pinned:
            reason = "overview-unpinned"
        elif not pipeline_present:
            reason = "pipeline-evidence-missing"
        elif raw_pipeline is not None and pipeline is None:
            reason = "pipeline-evidence-invalid"
        else:
            reason = "overview-incomplete"
        return {**base, "state": "incomplete", "reason": reason,
                "reasons": [str(item) for item in reasons[:10]],
                "failedJobIds": []}
    if pipeline is None:
        return {**base, "state": "none", "failedJobIds": []}
    pipeline_sha = pipeline.get("sha")
    if not isinstance(pipeline_sha, str) or not pipeline_sha.lower() \
            or pipeline_sha.lower() != str(head or "").lower():
        state = "stale" if isinstance(pipeline_sha, str) and pipeline_sha else "unpinned"
        reason = "pipeline-sha-mismatch" if pipeline_sha else "pipeline-sha-missing"
        return {**base, "state": state, "reason": reason, "failedJobIds": []}
    return {
        "state": str(pipeline.get("status") or "unknown"),
        "pipelineId": pipeline.get("id"),
        "sha": pipeline.get("sha"),
        "complete": True,
        "pinned": True,
        "failedJobIds": pipeline.get("failed_job_ids") or [],
    }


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
    completeness = (diff.get("completeness")
                    if isinstance(diff.get("completeness"), dict) else {})
    pinned = (dcode == 0
              and completeness.get("comprehensive") is True
              and completeness.get("pinned") is True
              and all(refs.get(name) for name in ("base_sha", "start_sha", "head_sha")))
    if not pinned or not head or diff_head != head:
        patch["reason"] = "diff-incomplete-or-unpinned"
    elif not chunks:
        patch["reason"] = "diff-incomplete"
    else:
        total = int(chunks.get("total_chunks") or 0)
        if total > 100:
            patch["reason"] = "diff-too-large-to-prove"
        expect = {"mr_url": str(diff.get("mr_url") or ident["url"]),
                  "sha": diff_head,
                  "base_sha": base, "start_sha": start, "head_sha": diff_head}
        try:
            raw = (_read_chunks(runner, scripts_dir, common,
                                handle=str(chunks.get("handle")), total=total,
                                expect=expect)
                   if 0 < total <= 100 else [])
        except TGitError as error:
            patch["reason"] = error.code
        else:
            if raw or not total:
                files = diffnorm.gitlab_files(raw)
                normalized = diffnorm.normalize(files)
                if normalized.get("problems"):
                    patch["reason"] = "diff-parts-incomplete"
                else:
                    patch = {"evidence": "gitlab-diff", "reason": None,
                             "files": files, "normalized": normalized}
    commits = (_git_commits(runner, repo, base, head) if repo is not None
               else {"evidence": "unavailable", "reason": "no-local-repository",
                     "count": None, "order": []})
    ci = gitlab_ci_from_overview(overview, head, exit_code=code)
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
