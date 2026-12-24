"""Offline integration tests for MR diagnostics rebase_failed in overview and set-draft."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402

SHA_A = "a" * 40
BASE_SHA = "0" * 40
START_SHA = "1" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"
MERGE_ERROR = "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."


class FakeDiagnosticsAPI:
    """Minimal fake GitLab API runner for overview and set-draft diagnostics."""

    def __init__(self, *, fail_optional_reads: bool = False) -> None:
        self.fail_optional_reads = fail_optional_reads
        self.user = {"id": 9, "username": "dev"}
        self.mr: dict[str, Any] = {
            "iid": 15,
            "web_url": MR_URL,
            "state": "opened",
            "draft": True,
            "title": "Draft: feat: add endpoint",
            "description": "Body",
            "source_branch": "feat/ep",
            "target_branch": "main",
            "sha": SHA_A,
            "detailed_merge_status": "draft_status",
            "has_conflicts": False,
            "merge_error": MERGE_ERROR,
            "head_pipeline": {
                "id": 101,
                "sha": SHA_A,
                "status": "success",
                "web_url": "https://gitlab.corp.internal/org/svc/-/pipelines/101",
            },
            "diff_refs": {"base_sha": BASE_SHA, "start_sha": START_SHA, "head_sha": SHA_A},
        }

    def __call__(self, argv: list[str], *, input=None, **kwargs: Any) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        raw_path = argv[-1]
        path = raw_path.split("?", 1)[0]
        body = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8")) if "--input" in argv else None

        if path == "/user":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.user), stderr="")
        if path.endswith("/merge_requests/15"):
            if method == "GET":
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
            if method == "PUT":
                title = str((body or {}).get("title") or self.mr["title"])
                is_draft = title.startswith("Draft:")
                self.mr["title"] = title
                self.mr["draft"] = is_draft
                self.mr["detailed_merge_status"] = "draft_status" if is_draft else "mergeable"
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
        if self.fail_optional_reads and ("/approvals" in path or "/statuses" in path or "/status" in path):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr=json.dumps({"message": f"optional read failed: {path}"})
            )
        if path.endswith("/discussions"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([]), stderr="")
        if path.endswith("/approvals"):
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"approved": True, "approved_by": []}), stderr=""
            )
        if path.endswith("/pipelines"):
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps([self.mr["head_pipeline"]]), stderr=""
            )
        if path.endswith("/pipelines/101/jobs"):
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps([{"id": 201, "name": "test", "status": "success", "stage": "test"}]),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({}), stderr="")


def _cli(argv: list[str], client: GitLabClient) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


def _issue_codes(payload: dict[str, Any]) -> list[str]:
    diagnostics = payload.get("diagnostics") or {}
    issues = diagnostics.get("issues") or []
    return [str(item.get("code")) for item in issues if isinstance(item, dict)]


class TestMrDiagnosticsRebaseFailed(unittest.TestCase):
    def test_overview_reports_rebase_failed_for_draft_status_green_ci(self) -> None:
        api = FakeDiagnosticsAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = _cli(["overview", "--url", MR_URL, *common], client)
        self.assertEqual(code, 0)
        self.assertTrue(out.get("ok"))
        self.assertIn("rebase_failed", _issue_codes(out))

    def test_set_draft_both_ways_reports_rebase_failed(self) -> None:
        api = FakeDiagnosticsAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_ready, o_ready = _cli(["set-draft", "--url", MR_URL, "--ready", *common], client)
            self.assertEqual(c_ready, 0)
            self.assertTrue(o_ready.get("ok"))
            self.assertTrue(o_ready.get("verified"))
            self.assertIn("rebase_failed", _issue_codes(o_ready))

            c_draft, o_draft = _cli(["set-draft", "--url", MR_URL, "--draft", *common], client)
            self.assertEqual(c_draft, 0)
            self.assertTrue(o_draft.get("ok"))
            self.assertTrue(o_draft.get("verified"))
            self.assertIn("rebase_failed", _issue_codes(o_draft))

    def test_optional_read_failures_preserve_ok_verified_and_errors(self) -> None:
        api = FakeDiagnosticsAPI(fail_optional_reads=True)
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_ov, o_ov = _cli(["overview", "--url", MR_URL, *common], client)
            self.assertEqual(c_ov, 0)
            self.assertTrue(o_ov.get("ok"))
            self.assertTrue((o_ov.get("diagnostics") or {}).get("unknown"))
            self.assertIn("rebase_failed", _issue_codes(o_ov))

            c_sd, o_sd = _cli(["set-draft", "--url", MR_URL, "--ready", *common], client)
            self.assertEqual(c_sd, 0)
            self.assertTrue(o_sd.get("ok"))
            self.assertTrue(o_sd.get("verified"))
            self.assertTrue((o_sd.get("diagnostics") or {}).get("unknown"))
            self.assertIn("rebase_failed", _issue_codes(o_sd))


if __name__ == "__main__":
    unittest.main()
