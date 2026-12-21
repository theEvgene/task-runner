"""Slice 2 tests: MR lifecycle, strict inline diff comments, approvals, and existing MR diffs."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
import sys

sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
BASE_SHA = "0" * 40
START_SHA = "1" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"


class FakeLifecycleAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.user = {"id": 9, "username": "reviewer-dev"}
        self.branch_sha = SHA_A
        self.existing_mrs: list[dict[str, Any]] = []
        self.mr: dict[str, Any] = {
            "iid": 15,
            "web_url": MR_URL,
            "state": "opened",
            "draft": False,
            "title": "feat: add endpoint",
            "description": "Original body line.",
            "source_branch": "feat/ep",
            "target_branch": "main",
            "sha": SHA_A,
            "squash": True,
            "force_remove_source_branch": True,
            "diff_refs": {"base_sha": BASE_SHA, "start_sha": START_SHA, "head_sha": SHA_A},
        }
        self.diffs = [
            {
                "old_path": "src/api.py",
                "new_path": "src/api.py",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": False,
                "collapsed": False,
                "too_large": False,
                "diff": "@@ -5,4 +5,5 @@\n ctx5\n-del6\n+add6\n+add7\n ctx8\n",
            }
        ]
        self.versions = [{"id": 1, "overflow": False, "without_files": False}]
        self.approved_by: list[dict[str, Any]] = []
        self.discussions: dict[str, dict[str, Any]] = {}
        self.next_id = 500
        self.drop_next_approve = False

    def __call__(self, argv: list[str], *, input=None, **kwargs) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        assert kwargs.get("stdin") == subprocess.DEVNULL
        body = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8")) if "--input" in argv else None
        self.calls.append((method, path, body))

        if path == "/user":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.user), stderr="")
        if path.endswith("/projects/org%2Fsvc") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 3, "default_branch": "main"}), stderr="")
        if "/repository/branches/" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"commit": {"id": self.branch_sha}}), stderr="")
        if "/merge_requests?state=opened" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.existing_mrs), stderr="")
        if path.endswith("/merge_requests") and method == "POST":
            assert "draft" not in body, f"non-writable draft field sent in POST: {body}"
            title = str(body.get("title") or "")
            self.mr["title"] = title
            self.mr["draft"] = title.lower().startswith(("draft:", "[draft]", "(draft)", "wip:", "[wip]", "(wip)"))
            self.mr["description"] = body.get("description", "")
            self.mr["squash"] = bool(body.get("squash"))
            self.mr["force_remove_source_branch"] = bool(body.get("remove_source_branch"))
            self.mr["target_branch"] = body.get("target_branch")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
        if path.endswith("/merge_requests/15") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
        if path.endswith("/merge_requests/15") and method == "PUT":
            if "title" in body:
                self.mr["title"] = body["title"]
                self.mr["draft"] = body["title"].lower().startswith("draft:")
            if "description" in body:
                self.mr["description"] = body["description"]
            if body.get("state_event") == "close":
                self.mr["state"] = "closed"
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
        if path.endswith("/uploads") and method == "POST":
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"alt": "shot", "url": "/uploads/abc123/shot.png", "markdown": "![shot](/uploads/abc123/shot.png)"}),
                stderr="",
            )
        if "/versions?" in path:
            rows = self.versions if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/diffs?" in path:
            rows = self.diffs if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if path.endswith("/approvals"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"approved_by": self.approved_by}), stderr="")
        if path.endswith("/approve") and method == "POST":
            if self.drop_next_approve:
                self.approved_by = [{"user": self.user}]
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="timeout")
            self.approved_by = [{"user": self.user}]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 15}), stderr="")
        if path.endswith("/discussions") and method == "POST":
            self.next_id += 1
            did = f"inline-{self.next_id}"
            disc = {
                "id": did,
                "individual_note": False,
                "notes": [
                    {
                        "id": self.next_id,
                        "author": self.user,
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "body": body["body"],
                        "position": body["position"],
                    }
                ],
            }
            self.discussions[did] = disc
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(disc), stderr="")
        if "/discussions/inline-" in path and method == "GET":
            did = path.rsplit("/", 1)[-1]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.discussions.get(did, {})), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 {method} {path}")


def _cli(argv: list[str], client: GitLabClient) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class MRAndReviewFlowTests(unittest.TestCase):
    def test_create_mr_defaults_and_existing_mr_differences(self) -> None:
        api = FakeLifecycleAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            # Create Draft MR with omitted --target-branch -> defaults to project's 'main'
            code, out = _cli(
                [
                    "create-mr",
                    "--host",
                    "gitlab.corp.internal",
                    "--project",
                    "org/svc",
                    "--source-branch",
                    "feat/ep",
                    "--expected-sha",
                    SHA_A,
                    "--title",
                    "feat: add endpoint",
                    "--draft",
                    *common,
                ],
                client,
            )
            self.assertEqual(code, 0)
            self.assertFalse(out["already_exists"])
            self.assertEqual(out["mr_url"], MR_URL)
            self.assertTrue(out["mr"]["draft"])
            self.assertTrue(out["mr"]["squash"])
            self.assertTrue(out["mr"]["remove_source_branch"])
            self.assertEqual(out["mr"]["target_branch"], "main")

            # Now MR exists as Draft: call create-mr requesting Ready + diff title -> reports exact differences
            api.existing_mrs = [api.mr]
            code2, out2 = _cli(
                [
                    "create-mr",
                    "--host",
                    "gitlab.corp.internal",
                    "--project",
                    "org/svc",
                    "--source-branch",
                    "feat/ep",
                    "--expected-sha",
                    SHA_A,
                    "--title",
                    "feat: renamed title",
                    "--ready",
                    *common,
                ],
                client,
            )
            self.assertEqual(code2, 0)
            self.assertTrue(out2["already_exists"])
            self.assertEqual(out2["mr_url"], MR_URL)
            diff_fields = {d["field"] for d in out2["differences"]}
            self.assertIn("draft", diff_fields)
            self.assertIn("title", diff_fields)

    def test_create_mr_emits_canonical_mr_url_on_new_and_existing_paths(self) -> None:
        api = FakeLifecycleAPI()
        api.mr["web_url"] = "https://GitLab.Corp.Internal/org/svc/-/merge_requests/15/"
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            base_args = [
                "create-mr",
                "--host", "gitlab.corp.internal",
                "--project", "org/svc",
                "--source-branch", "feat/ep",
                "--expected-sha", SHA_A,
                "--title", "feat: add endpoint",
                *common,
            ]
            code, created = _cli(base_args, client)
            self.assertEqual(code, 0)
            self.assertFalse(created["already_exists"])
            self.assertEqual(created["mr_url"], MR_URL)

            api.existing_mrs = [api.mr]
            code, existing = _cli(base_args, client)
            self.assertEqual(code, 0)
            self.assertTrue(existing["already_exists"])
            self.assertEqual(existing["mr_url"], MR_URL)

    def test_set_draft_append_image_and_immediate_close(self) -> None:
        api = FakeLifecycleAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "shot.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]

            api.mr["draft"] = True
            api.mr["title"] = "Draft: feat: add endpoint"
            c1, o1 = _cli(["set-draft", "--url", MR_URL, "--ready", *common], client)
            self.assertEqual(c1, 0)
            self.assertFalse(o1["mr"]["draft"])

            # Mutate description right before append-image to ensure fresh readback preserves concurrent edit
            api.mr["description"] = "Line A\nConcurrent edit B"
            c2, o2 = _cli(["append-image", "--url", MR_URL, "--image-file", str(img), *common], client)
            self.assertEqual(c2, 0)
            self.assertTrue(api.mr["description"].startswith("Line A\nConcurrent edit B"))
            self.assertTrue(api.mr["description"].endswith("![shot](/uploads/abc123/shot.png)"))
            self.assertEqual(o2["upload_url"], "/uploads/abc123/shot.png")

            # Close MR without any second confirmation
            c3, o3 = _cli(["close-mr", "--url", MR_URL, *common], client)
            self.assertEqual(c3, 0)
            self.assertEqual(o3["mr"]["state"], "closed")

    def test_inline_comment_strict_added_context_and_never_moves_deleted(self) -> None:
        api = FakeLifecycleAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]

            # Line 6 is added ('+') -> position has new_line=6 and NO old_line
            c_add, o_add = _cli(
                ["comment-line", "--url", MR_URL, "--path", "src/api.py", "--new-line", "6", "--expected-sha", SHA_A, "--body", "Nice", *common],
                client,
            )
            self.assertEqual(c_add, 0)
            self.assertEqual(o_add["position"]["new_line"], 6)
            self.assertNotIn("old_line", o_add["position"])

            # Line 8 is context (' ') -> new_line=8 AND old_line=7
            c_ctx, o_ctx = _cli(
                ["comment-line", "--url", MR_URL, "--path", "src/api.py", "--new-line", "8", "--expected-sha", SHA_A, "--body", "Ctx", *common],
                client,
            )
            self.assertEqual(c_ctx, 0)
            self.assertEqual(o_ctx["position"]["new_line"], 8)
            self.assertEqual(o_ctx["position"]["old_line"], 7)

            # Line 20 is outside hunk -> fails closed, never moves to line 8
            c_out, o_out = _cli(
                ["comment-line", "--url", MR_URL, "--path", "src/api.py", "--new-line", "20", "--expected-sha", SHA_A, "--body", "Miss", *common],
                client,
            )
            self.assertEqual(c_out, 1)
            self.assertEqual(o_out["error"]["code"], "invalid_diff_position")
            self.assertEqual(o_out["error"]["details"]["requested_new_line"], 20)

    def test_approve_blocks_unsupported_host_and_returns_both_shas_on_corporate_change(self) -> None:
        api = FakeLifecycleAPI()
        client = GitLabClient(runner=api)
        corporate_url = MR_URL.replace("gitlab.corp.internal", "gitlab.tcsbank.ru")
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            # Approval exists only on the corporate host; unsupported hosts are blocked
            for extra in ([], ["--plan"]):
                code, out = _cli(["approve", "--url", MR_URL, "--expected-sha", SHA_A, *extra, *common], client)
                self.assertEqual(code, 1, out)
                self.assertEqual(out["error"]["code"], "devplatform_host_unsupported")
            self.assertFalse(any(method == "POST" and path.endswith("/approve") for method, path, _ in api.calls))
            self.assertFalse(any(path.endswith("/approvals") for _, path, _ in api.calls))

            # MR moved to SHA_A while caller reviewed SHA_B on corporate host
            c_drift, o_drift = _cli(["approve", "--url", corporate_url, "--expected-sha", SHA_B, *common], client)
            self.assertEqual(c_drift, 1)
            self.assertEqual(o_drift["error"]["details"]["expected_sha"], SHA_B)
            self.assertEqual(o_drift["error"]["details"]["observed_sha"], SHA_A)
            self.assertEqual(o_drift["next_actions"][0]["kind"], "diff")

            # Plan on corporate host stays offline and targets Spirit only
            c_plan, o_plan = _cli(["approve", "--url", corporate_url, "--expected-sha", SHA_A, "--plan", *common], client)
            self.assertEqual(c_plan, 0, o_plan)
            self.assertTrue(o_plan["planned"])
            self.assertTrue(o_plan["endpoint"].endswith("/approvals"))

    def test_corporate_approve_uses_devplatform_post_and_resumes_original_uuid_without_reposting(self) -> None:
        from t_gitlab import core_approval
        api = FakeLifecycleAPI()
        client = GitLabClient(runner=api)
        corporate_url = MR_URL.replace("gitlab.corp.internal", "gitlab.tcsbank.ru")
        op_id = "corp-approve-identity"
        actor_uuid = "11111111-1111-4111-8111-111111111111"
        other_uuid = "22222222-2222-4222-8222-222222222222"
        posted = []

        resolved = []

        def resolve(_client, actor, project, iid, sha):
            resolved.append((actor, project, iid, sha))
            return actor_uuid

        def post(_client, project, iid, sha, actor_id):
            posted.append((project, iid, sha, actor_id))
            return {"created": True, "http_status": 201}

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(patch("t_gitlab.devplatform.resolve_actor_id", side_effect=resolve))
            stack.enter_context(patch("t_gitlab.devplatform.post_approval", side_effect=post))
            if hasattr(core_approval, "resolve_actor_id"):
                stack.enter_context(patch.object(core_approval, "resolve_actor_id", side_effect=resolve))
            if hasattr(core_approval, "post_approval"):
                stack.enter_context(patch.object(core_approval, "post_approval", side_effect=post))
            read = stack.enter_context(patch("t_gitlab.devplatform.read_devplatform"))
            read.return_value = {"approved_by": [{"user": {"id": other_uuid, "username": "other-reviewer"}}]}
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = _cli(["approve", "--url", corporate_url, "--expected-sha", SHA_A, "--op-id", op_id, *common], client)
            self.assertEqual(code, 5, out)
            self.assertEqual(posted, [("org%2Fsvc", 15, SHA_A, actor_uuid)])
            api.user = {"id": 10, "username": "other-reviewer"}
            read.return_value = {"approved_by": [{"user": {"id": other_uuid, "username": "other-reviewer"}}]}
            code, out = _cli(["resume", "--op-id", op_id, *common], client)
            self.assertEqual(code, 5, out)
            self.assertIsNone(out["applied"])
            read.return_value = {"approved_by": [{"user": {"id": actor_uuid, "username": "reviewer-dev"}}]}
            code, out = _cli(["resume", "--op-id", op_id, *common], client)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["account"], "reviewer-dev")
            self.assertTrue(out["verified"])
        self.assertEqual(len(posted), 1)
        self.assertEqual(resolved, [("reviewer-dev", "org%2Fsvc", 15, SHA_A)])
        self.assertFalse(any(method == "POST" and path.endswith("/approve") for method, path, _ in api.calls))
        self.assertFalse(any(path.endswith("/approvals") for _, path, _ in api.calls))


if __name__ == "__main__":
    unittest.main()
