"""Shared offline GitLab fake and CLI runner for t-gitlab merge/CI tests."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from threading import RLock
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

SHA1, SHA2 = "a" * 40, "b" * 40
MERGE_SHA, SQUASH_SHA = "c" * 40, "d" * 40
URL1 = "https://gitlab.corp.internal/team/app/-/merge_requests/11"
URL2 = "https://gitlab.corp.internal/team/app/-/merge_requests/12"
KEY1 = ("team%2Fapp", "11")
KEY2 = ("team%2Fapp", "12")
MR_PATH = re.compile(r"^/projects/([^/]+)/merge_requests/(\d+)")

COMPLETE = {"comprehensive": True, "truncated": False, "server_limits_hit": False, "reasons": []}


def mr_doc(iid: int, head: str) -> dict[str, Any]:
    return {
        "iid": iid,
        "web_url": f"https://gitlab.corp.internal/team/app/-/merge_requests/{iid}",
        "title": f"feat: mr {iid}",
        "state": "opened",
        "draft": False,
        "sha": head,
        "source_branch": f"feat/{iid}",
        "target_branch": "main",
        "squash": True,
        "force_remove_source_branch": False,
        "detailed_merge_status": "mergeable",
        "has_conflicts": False,
    }


class FakeGitLab:
    def __init__(self) -> None:
        self.mrs: dict[tuple[str, str], dict[str, Any]] = {}
        self.approvals: dict[tuple[str, str], Any] = {}
        self.rules: dict[tuple[str, str], Any] = {}
        self.discussions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.pipelines: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.details: dict[int, dict[str, Any]] = {}
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.pipeline_frames: list[list[dict[str, Any]]] | None = None
        self.pipeline_calls = 0
        self.merge_calls: list[dict[str, Any]] = []
        self.merge_behavior = "ok"
        self.fail_mr_get_once_after_merge = 0

    def add_mr(self, key: tuple[str, str], head: str) -> None:
        self.mrs[key] = mr_doc(int(key[1]), head)
        self.approvals[key] = {"approved_by": []}
        self.rules[key] = {"rules": []}
        self.discussions[key] = []

    def _key(self, path: str) -> tuple[tuple[str, str] | None, str]:
        match = MR_PATH.match(path)
        if not match:
            return None, ""
        return (match.group(1), match.group(2)), path[match.end():]

    def get(self, host: str, path: str) -> Any:
        bare = path.split("?")[0]
        project_pipeline = re.match(r"^/projects/[^/]+/pipelines/(\d+)$", bare)
        if project_pipeline:
            pid = int(project_pipeline.group(1))
            if pid not in self.details:
                raise TGitlabError("gitlab_not_found", f"pipeline {pid} unavailable", exit_code=1)
            return dict(self.details[pid])
        key, suffix = self._key(bare)
        if key is None:
            raise TGitlabError("gitlab_not_found", f"unhandled GET {path}", exit_code=1)
        if suffix == "":
            if self.fail_mr_get_once_after_merge and self.merge_calls:
                self.fail_mr_get_once_after_merge -= 1
                raise TGitlabError("gitlab_unavailable", "503 Service Unavailable", exit_code=1)
            if key not in self.mrs:
                raise TGitlabError("mr_unavailable", f"MR {key} unavailable", exit_code=1)
            return dict(self.mrs[key])
        if suffix == "/approvals":
            if key in self.approvals:
                return self.approvals[key]
            raise TGitlabError("gitlab_not_found", "approvals unavailable", exit_code=1)
        if suffix == "/approval_state":
            if key in self.rules:
                return self.rules[key]
            raise TGitlabError("gitlab_not_found", "approval rules unavailable", exit_code=1)
        if suffix.startswith("/discussions"):
            return list(self.discussions.get(key, []))
        if suffix == "/pipelines":
            return list(self.pipelines.get(key, []))
        pipeline = re.match(r"^/pipelines/(\d+)$", suffix)
        if pipeline:
            pid = int(pipeline.group(1))
            if pid not in self.details:
                raise TGitlabError("gitlab_not_found", f"pipeline {pid} unavailable", exit_code=1)
            return dict(self.details[pid])
        raise TGitlabError("gitlab_not_found", f"unhandled GET {path}", exit_code=1)

    def paginate(self, host: str, path: str) -> dict[str, Any]:
        bare = path.split("?")[0]
        project_jobs = re.match(r"^/projects/[^/]+/pipelines/(\d+)/jobs$", bare)
        if project_jobs:
            return {"items": list(self.jobs.get(int(project_jobs.group(1)), [])), "completeness": dict(COMPLETE)}
        if bare.endswith("/trigger_jobs") or bare.endswith("/bridges"):
            return {"items": [], "completeness": dict(COMPLETE)}
        key, suffix = self._key(bare)
        if key is None:
            raise TGitlabError("gitlab_not_found", f"unhandled paginate {path}", exit_code=1)
        if suffix.startswith("/discussions"):
            return {"items": list(self.discussions.get(key, [])), "completeness": dict(COMPLETE)}
        if suffix == "/pipelines":
            if self.pipeline_frames is not None:
                index = min(self.pipeline_calls, len(self.pipeline_frames) - 1)
                rows = self.pipeline_frames[index]
                self.pipeline_calls += 1
                return {"items": list(rows), "completeness": dict(COMPLETE)}
            return {"items": list(self.pipelines.get(key, [])), "completeness": dict(COMPLETE)}
        pipeline = re.match(r"^/pipelines/(\d+)/jobs$", suffix)
        if pipeline:
            return {"items": list(self.jobs.get(int(pipeline.group(1)), [])), "completeness": dict(COMPLETE)}
        if suffix.endswith("/trigger_jobs") or suffix.endswith("/bridges"):
            return {"items": [], "completeness": dict(COMPLETE)}
        raise TGitlabError("gitlab_not_found", f"unhandled paginate {path}", exit_code=1)

    def put(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        key, suffix = self._key(path.split("?")[0])
        if key is None or suffix != "/merge":
            raise TGitlabError("gitlab_not_found", f"unhandled PUT {path}", exit_code=1)
        self.merge_calls.append(dict(body or {}))
        mr = self.mrs[key]
        if self.merge_behavior == "ok":
            mr.update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA if body and body.get("squash") else None,
            )
        return dict(mr)

    def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        raise TGitlabError("unexpected_post", f"unexpected POST {path}", exit_code=1)

    def get_text(self, host: str, path: str) -> str:
        return ""


# Both the environment and redirected stdout are process-wide. Nested CLI
# calls on the owning thread must still be able to enter the fixture.
_TIMINGS_LOCK = RLock()


@contextmanager
def isolated_timings():
    with _TIMINGS_LOCK, tempfile.TemporaryDirectory() as tmp:
        key = "T_OPERATION_TIMINGS_FILE"
        previous = os.environ.get(key)
        os.environ[key] = str(Path(tmp) / "timings.jsonl")
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


def run_cli(argv: list[str], client: FakeGitLab | None = None) -> tuple[int, dict[str, Any]]:
    buffer = io.StringIO()
    with isolated_timings(), redirect_stdout(buffer):
        code = main(argv, client=client)
    return code, json.loads(buffer.getvalue().strip())


def add_success_pipeline(fake: FakeGitLab, key: tuple[str, str], head: str, pid: int = 7) -> None:
    fake.pipelines[key] = [{"id": pid, "sha": head, "status": "success"}]
    fake.details[pid] = {"id": pid, "sha": head, "status": "success", "web_url": f"https://x/p/{pid}"}
    fake.jobs[pid] = []
