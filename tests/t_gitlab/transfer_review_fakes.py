"""Shared offline fake API and CLI helpers for transfer-review tests."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (SCRIPTS_DIR, SCRIPTS_DIR / "lan_bridge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
BASE_SHA = "0" * 40
START_SHA = "1" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/27"
OTHER_SHA = "c" * 40


def discussion(
    did: str,
    nid: int,
    body: str,
    path: str,
    new_line: int,
    *,
    author: str = "reviewer-dev",
    author_id: int = 9,
    system: bool = False,
    head_sha: str = SHA_A,
) -> dict[str, Any]:
    return {
        "id": did,
        "notes": [
            {
                "id": nid,
                "body": body,
                "system": system,
                "author": {"username": author, "id": author_id},
                "position": {
                    "position_type": "text",
                    "new_path": path,
                    "old_path": path,
                    "new_line": new_line,
                    "head_sha": head_sha,
                },
            }
        ],
    }


class TransferReviewAPI:
    """Fake `dp glab api` backing transfer-review plan/apply tests."""

    def __init__(
        self,
        *,
        path: str = "src/app.py",
        lines: list[str] | None = None,
        head_sha: str = SHA_A,
        diff_head_sha: str | None = None,
        diff_head_from_read: int = 1,
        discussions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.path = path
        self.lines = lines or [f"line{i}" for i in range(1, 9)]
        diff_lines = "".join(f"+{line}\n" for line in self.lines)
        self.diffs = [
            {
                "old_path": path,
                "new_path": path,
                "new_file": False,
                "deleted_file": False,
                "renamed_file": False,
                "collapsed": False,
                "too_large": False,
                "diff": f"@@ -0,0 +1,{len(self.lines)} @@\n{diff_lines}",
            }
        ]
        self.head_sha = head_sha
        self.diff_head_sha = diff_head_sha
        self.diff_head_from_read = diff_head_from_read
        self.mr_read_count = 0
        self.base_sha = BASE_SHA
        self.start_sha = START_SHA
        self.discussions = list(discussions or [])
        self.post_attempts = 0
        self.successful_posts = 0
        self.readback_calls = 0
        self.posted_bodies: list[str] = []
        self.post_paths: list[str] = []
        self.fail_post_at: int | None = None
        self.drop_next_post_storage = False
        self.next_note_id = 100

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        body = (
            json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8"))
            if "--input" in argv
            else {}
        )

        if path == "/user":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 9, "username": "reviewer-dev"}), stderr="")
        if path.endswith("/merge_requests/27") and method == "GET":
            self.mr_read_count += 1
            diff_head = self.head_sha
            if self.diff_head_sha is not None and self.mr_read_count >= self.diff_head_from_read:
                diff_head = self.diff_head_sha
            refs = {"base_sha": self.base_sha, "start_sha": self.start_sha, "head_sha": diff_head}
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"iid": 27, "web_url": MR_URL, "state": "opened", "sha": self.head_sha, "diff_refs": refs}),
                stderr="",
            )
        if "/diffs?" in path:
            rows = self.diffs if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/discussions?" in path and method == "GET":
            rows = self.discussions if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if path.endswith("/discussions") and method == "POST":
            self.post_attempts += 1
            self.post_paths.append(path)
            if self.fail_post_at is not None and self.post_attempts == self.fail_post_at:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 server error")
            self.successful_posts += 1
            self.next_note_id += 1
            nid = self.next_note_id
            self.posted_bodies.append(str(body.get("body") or ""))
            disc = {
                "id": f"d-{nid}",
                "notes": [
                    {
                        "id": nid,
                        "system": False,
                        "author": {"username": "reviewer-dev", "id": 9},
                        "body": body.get("body"),
                        "position": body.get("position"),
                    }
                ],
            }
            if not self.drop_next_post_storage:
                self.discussions.append(disc)
            else:
                self.drop_next_post_storage = False
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(disc), stderr="")
        if "/discussions/" in path and method == "GET":
            self.readback_calls += 1
            did = path.rsplit("/", 1)[-1]
            found = next((d for d in self.discussions if d.get("id") == did), {})
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 {method} {path}")


def cli(argv: list[str], api: TransferReviewAPI | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    client = GitLabClient(runner=api) if api is not None else None
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


def write_snapshot(
    root: Path,
    comments: list[dict[str, Any]],
    *,
    name: str = "snapshot.json",
    pr: int = 27,
    mr_url: str = MR_URL,
    expected_sha: str = SHA_A,
) -> Path:
    path = root / name
    path.write_text(
        json.dumps(
            {
                "schema": "t-gitlab/transfer-review-input/1",
                "pr": pr,
                "mr_url": mr_url,
                "expected_sha": expected_sha,
                "comments": comments,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def common(root: Path) -> list[str]:
    return [
        "--mode",
        "lenovo-local",
        "--state-dir",
        str(root / "state"),
        "--log-file",
        str(root / "log.jsonl"),
    ]


def comment(
    cid: str,
    body: str,
    line: int,
    response: str | None,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": cid,
        "body": body,
        "path": "src/app.py",
        "new_line": line,
        "response": response,
    }
    row.update(extra)
    return row
