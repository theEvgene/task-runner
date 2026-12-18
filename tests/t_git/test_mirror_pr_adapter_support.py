"""Offline fixture and provider double for real mirror-pr adapter tests.

Only external provider processes and the GitHub HTTP response are doubled here.
Configuration loading, route snapshots, file digests, MR identity checks and
readback validation run through the production adapter code.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from t_git.mirror_pr_config import build_adapter, load_config, sha256_file  # noqa: E402
from t_git.readers import parse_gitlab_url  # noqa: E402
from t_gitlab.core_mr import create_mr as core_create_mr  # noqa: E402

GITHUB_HOST = "github.example"
GITHUB_REPO = "owner/app"
GITLAB_HOST = "gitlab.example"
GITLAB_PROJECT = "group/app"
GITLAB_REMOTE = f"https://{GITLAB_HOST}/{GITLAB_PROJECT}.git"
PR_URL = f"https://{GITHUB_HOST}/{GITHUB_REPO}/pull/29"
MR_URL = f"https://{GITLAB_HOST}/{GITLAB_PROJECT}/-/merge_requests/7"
HEAD = "a" * 40
BASE = "b" * 40
START = "c" * 40
CONFIG_SCHEMA = "t-git-mirror-pr-config/1"


class AdapterFixture:
    """One validated mirror-pr configuration over real local files."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "source repo"
        self.repo.mkdir()
        self.shared = root / "lan-share"
        self.shared.mkdir()
        self.queue = root / "queue"
        for name in ("jobs", "results", "claims", "starts", "releases",
                     "reservations"):
            (self.queue / name).mkdir(parents=True)
        self.key = root / "key.bin"
        self.key.write_bytes(os.urandom(32))
        self.receipts = root / "receipts"
        self.receipts.mkdir()
        self.mapping_path = root / "mapping.json"
        self.mapping_path.write_text(json.dumps({
            "version": "mirror-mapping/1",
            "mirrors": {f"{GITLAB_HOST}/{GITLAB_PROJECT}": GITHUB_REPO},
        }), encoding="utf-8")
        self.bridge_path = root / "bridge.json"
        self.bridge_path.write_text(json.dumps({
            "schema": "task-runner/lan-targets/1",
            "default_target": "lenovo",
            "targets": {
                "lenovo": self.target_block(),
                "other": self.target_block(),
            },
        }), encoding="utf-8")
        self.config_path = root / "config.json"

    def target_block(self) -> dict[str, Any]:
        return {
            "queue_dir": str(self.queue),
            "key_file": str(self.key),
            "key_format": "raw",
            "lenovo_checkout": str(ROOT),
            "lenovo_python": sys.executable,
            "shared_dell_dir": str(self.shared),
            "shared_lenovo_dir": str(self.shared),
            "wait_seconds": 0.04,
            "poll_seconds": 0.005,
            "job_timeout_seconds": 120,
            "max_output_bytes": 65536,
        }

    def base_config(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": CONFIG_SCHEMA,
            "github_host": GITHUB_HOST,
            "github_repo": GITHUB_REPO,
            "gitlab_remote": GITLAB_REMOTE,
            "mapping_file": str(self.mapping_path),
            "repo": str(self.repo),
            "bridge_config": str(self.bridge_path),
            "bridge_target": "lenovo",
            "delivery": {
                "lenovo_checkout": str(self.root / "lenovo-checkout"),
                "lenovo_worktree": str(self.root / "lenovo-worktree"),
                "receipt_dir": str(self.receipts),
                "dialect": "cmd",
            },
            "base_branch": "master",
            "github_remote": "origin",
        }
        data.update(overrides)
        return data

    def write_config(self, **overrides: Any) -> str:
        self.config_path.write_text(
            json.dumps(self.base_config(**overrides), indent=2),
            encoding="utf-8")
        return str(self.config_path)

    def load(self, pr_url: str = PR_URL, **overrides: Any):
        path = self.write_config(**overrides)
        return load_config(path, pr_url)

    def adapter(self, runner: Any, pr_url: str = PR_URL, **overrides: Any):
        path = self.write_config(**overrides)
        return build_adapter(path, pr_url, runner)

    def sha256(self, path: Path | str) -> str:
        return sha256_file(str(path))


def _json(payload: Any, code: int = 0) -> tuple[int, str, str]:
    return code, json.dumps(payload, ensure_ascii=False), ""


class _FakeCreateGitLabClient:
    """GitLab client double feeding the real core create_mr readback path."""

    def __init__(self, *, runner: "FakeProviderRunner", url: str,
                 sha: str, draft: bool, iid: int) -> None:
        self.runner = runner
        self.url = url
        self.sha = sha
        self.draft = draft
        self.iid = iid
        self.mr: dict[str, Any] | None = None

    def get(self, host: str, path: str) -> Any:
        if "/repository/branches/" in path:
            return {"commit": {"id": self.sha}}
        if "/merge_requests?" in path:
            return []
        if path.endswith(f"/merge_requests/{self.iid}"):
            if self.mr is None:
                raise AssertionError("MR readback requested before POST")
            return self.mr
        raise AssertionError(f"unexpected GET {path}")

    def post(self, host: str, path: str, body: dict[str, Any]) -> Any:
        if not path.endswith("/merge_requests"):
            raise AssertionError(f"unexpected POST {path}")
        self.mr = {
            "iid": self.iid,
            "web_url": self.url,
            "state": self.runner.state,
            "draft": self.draft,
            "title": body.get("title"),
            "description": body.get("description", ""),
            "source_branch": body.get("source_branch"),
            "target_branch": body.get("target_branch"),
            "sha": self.sha,
            "squash": bool(body.get("squash")),
            "force_remove_source_branch": bool(
                body.get("remove_source_branch")),
        }
        return self.mr


class FakeProviderRunner:
    """Deterministic provider double that records every call."""

    def __init__(self, fixture: AdapterFixture) -> None:
        self.fixture = fixture
        self.trace: list[list[str]] = []
        self.mr_url = MR_URL
        self.source_branch = "feature/topic"
        self.target_branch = "master"
        self.head = HEAD
        self.base = BASE
        self.start = START
        self.state = "opened"
        self.draft = True
        self.title = "Fixture mirror MR"
        self.github_head = HEAD
        self.github_base = BASE
        self.github_branch = "master"
        self.github_ref_name = "master"
        self.github_pr_state = "open"
        self.github_source_ref = "feature/topic"
        self.github_target_ref = "master"
        self.pull_head_repo = GITHUB_REPO
        self.pull_head_ref = self.github_source_ref
        self.pull_head_sha: str | None = None
        self.resume_mr: dict[str, Any] | None = None
        self.resume_error = "op_not_found"
        self.created_url = self.mr_url
        self.created_url_error: tuple[int, dict[str, Any]] | None = None
        self.set_draft_status = "ok"
        self.overview_hook: Callable[[dict[str, Any], int], None] | None = None
        self.diff_hook: Callable[[dict[str, Any], int], None] | None = None
        self.create_hook: Callable[[dict[str, Any], list[str]], None] | None = None
        self.set_draft_hook: Callable[[dict[str, Any], list[str]], None] | None = None
        self.overview_calls = 0
        self.diff_calls = 0
        self.create_calls = 0
        self.set_draft_calls = 0

    # -- payload builders -------------------------------------------------
    def overview_payload(self, url: str) -> dict[str, Any]:
        ident = parse_gitlab_url(url)
        return {
            "schema": "t-gitlab/1",
            "ok": True,
            "command": "overview",
            "mr_url": url,
            "mr": {
                "iid": ident["iid"],
                "title": self.title,
                "state": self.state,
                "draft": self.draft,
                "sha": self.head,
                "source_branch": self.source_branch,
                "target_branch": self.target_branch,
                "merge_status": "can_be_merged",
                "squash": False,
                "remove_source_branch": True,
            },
            "pipeline": {"id": 1, "status": "success", "sha": self.head},
            "completeness": {
                "comprehensive": True, "truncated": False,
                "server_limits_hit": False, "pinned": True, "reasons": [],
            },
        }

    def diff_payload(self, url: str) -> dict[str, Any]:
        return {
            "schema": "t-gitlab/1",
            "ok": False,
            "command": "diff",
            "mr_url": url,
            "sha": self.head,
            "diff_refs": {
                "base_sha": self.base,
                "start_sha": self.start,
                "head_sha": self.head,
            },
            "completeness": {"comprehensive": False, "pinned": False},
            "chunks": {},
        }

    def create_payload(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        if self.created_url_error is not None:
            return self.created_url_error
        url = self.created_url
        expected = argv[argv.index("--expected-sha") + 1]
        source = argv[argv.index("--source-branch") + 1]
        target = argv[argv.index("--target-branch") + 1]
        draft = "--draft" in argv
        title = Path(argv[argv.index("--title-file") + 1]).read_text(
            encoding="utf-8")
        description = Path(argv[argv.index("--description-file") + 1]).read_text(
            encoding="utf-8")
        host = argv[argv.index("--host") + 1]
        project = argv[argv.index("--project") + 1]
        client = _FakeCreateGitLabClient(
            runner=self, url=url, sha=expected, draft=draft,
            iid=parse_gitlab_url(url)["iid"])
        result, code = core_create_mr(
            client, host=host, project=project, source_branch=source,
            expected_sha=expected, title=title, description=description,
            target_branch=target, draft=draft)
        return code, result

    def set_draft_payload(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        url = argv[argv.index("--url") + 1]
        ident = parse_gitlab_url(url)
        draft = "--draft" in argv
        status = self.set_draft_status
        return 0, {
            "schema": "t-gitlab/1",
            "ok": status == "ok",
            "verified": status == "ok",
            "command": "set-draft",
            "mr_url": url,
            "mr": {
                "url": url,
                "iid": ident["iid"],
                "state": self.state,
                "draft": draft if status == "ok" else not draft,
                "sha": self.head,
                "source_branch": self.source_branch,
                "target_branch": self.target_branch,
            },
        }

    # -- runner -----------------------------------------------------------
    def _gh_api(self, argv: list[str]) -> tuple[int, str, str]:
        endpoint = argv[argv.index("--method") + 2]
        if endpoint.startswith("repos/") and "/git/ref/heads/" in endpoint:
            branch = endpoint.rsplit("/", 1)[1].replace("%2F", "/").replace("%2f", "/")
            if branch != self.github_ref_name:
                return 0, "HTTP/1.1 404 Not Found\r\n\r\n" + json.dumps(
                    {"message": "Not Found"}), ""
            return 0, "HTTP/1.1 200 OK\r\n\r\n" + json.dumps({
                "ref": f"refs/heads/{branch}",
                "object": {"type": "commit", "sha": self.github_head},
            }), ""
        if "/pulls/29" in endpoint:
            return 0, "HTTP/1.1 200 OK\r\n\r\n" + json.dumps({
                "html_url": PR_URL,
                "number": 29,
                "state": self.github_pr_state,
                "merged": False,
                "draft": False,
                "title": "Fixture PR",
                "body": "Fixture body",
                "head": {"ref": self.pull_head_ref,
                         "sha": self.pull_head_sha or self.github_head,
                         "repo": {"full_name": self.pull_head_repo}},
                "base": {"ref": self.github_target_ref, "sha": self.github_base},
            }), ""
        raise AssertionError(f"unexpected gh api endpoint: {endpoint}")

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        parts = [str(part) for part in argv]
        self.trace.append(parts)
        if parts[0] == "gh":
            if parts[1] == "repo":
                return _json({
                    "url": f"https://{GITHUB_HOST}/{GITHUB_REPO}",
                    "visibility": "PRIVATE",
                    "nameWithOwner": GITHUB_REPO,
                })
            if parts[1] == "api":
                return self._gh_api(parts)
            if parts[1] == "pr" and parts[2] == "view":
                url = parts[3]
                return _json({
                    "url": url,
                    "number": 29,
                    "state": self.github_pr_state.upper(),
                    "isDraft": False,
                    "title": "Fixture PR",
                    "headRefName": self.github_source_ref,
                    "headRefOid": self.github_head,
                    "baseRefName": self.github_target_ref,
                    "baseRefOid": self.github_base,
                    "commits": [],
                    "statusCheckRollup": [],
                    "mergeStateStatus": "CLEAN",
                })
            raise AssertionError(f"unexpected gh command: {parts}")
        if parts[0] == "git":
            if "rev-list" in parts or "log" in parts:
                return 0, "", ""
            if "merge-base" in parts and "--is-ancestor" in parts:
                return 0, "", ""
            if "merge-base" in parts:
                return 0, self.github_base + "\n", ""
            if "cat-file" in parts or "fetch" in parts or "push" in parts:
                return 0, "", ""
            raise AssertionError(f"unexpected git command: {parts}")
        if len(parts) > 2 and Path(parts[1]).name == "t-gitlab.py":
            command = parts[2]
            if command == "overview":
                self.overview_calls += 1
                url = parts[parts.index("--url") + 1]
                payload = self.overview_payload(url)
                if self.overview_hook is not None:
                    self.overview_hook(payload, self.overview_calls)
                return _json(payload)
            if command == "diff":
                self.diff_calls += 1
                url = parts[parts.index("--url") + 1]
                payload = self.diff_payload(url)
                if self.diff_hook is not None:
                    self.diff_hook(payload, self.diff_calls)
                return _json(payload)
            if command == "resume":
                if self.resume_mr is not None:
                    return _json({
                        "schema": "t-gitlab/1",
                        "ok": True,
                        "command": "resume",
                        "result": {"mr": self.resume_mr},
                    })
                return _json({
                    "schema": "t-gitlab/1",
                    "ok": False,
                    "error": {"code": self.resume_error},
                }, 1)
            if command == "create-mr":
                self.create_calls += 1
                code, payload = self.create_payload(parts)
                if self.create_hook is not None:
                    self.create_hook(payload, parts)
                return _json(payload, code)
            if command == "set-draft":
                self.set_draft_calls += 1
                code, payload = self.set_draft_payload(parts)
                if self.set_draft_hook is not None:
                    self.set_draft_hook(payload, parts)
                return _json(payload, code)
            raise AssertionError(f"unexpected t-gitlab command: {command}")
        raise AssertionError(f"unexpected runner command: {parts}")

    def gitlab_commands(self) -> list[tuple[str, list[str]]]:
        rows = []
        for parts in self.trace:
            if len(parts) > 2 and Path(parts[1]).name == "t-gitlab.py":
                rows.append((parts[2], parts))
        return rows
