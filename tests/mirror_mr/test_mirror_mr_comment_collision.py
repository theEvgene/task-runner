"""Production comment mutations must disambiguate GitHub numeric IDs."""

from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

REPO = "o/r"
PR_NUMBER = 1
SHARED_ID = 42
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/comments/{SHARED_ID}"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/comments/{SHARED_ID}"
REVIEW_NODE_ID = "PRRC_foreign_review_42"
ISSUE_NODE_ID = "IC_owned_issue_42"


def _review_row(body: str = "foreign review body") -> dict:
    return {
        "id": SHARED_ID,
        "node_id": REVIEW_NODE_ID,
        "body": body,
        "path": "src/app.py",
        "line": 7,
        "side": "RIGHT",
        "commit_id": "b" * 40,
        "outdated": False,
        "user": {"login": "foreign-reviewer"},
    }


def _issue_row(body: str = "owned issue body") -> dict:
    return {
        "id": SHARED_ID,
        "node_id": ISSUE_NODE_ID,
        "body": body,
        "user": {"login": "mirror-fixture"},
    }


class CollisionGitHub:
    """Production ``_gh`` double with one numeric ID on two endpoints."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    @property
    def writes(self) -> list[tuple]:
        return [call for call in self.calls if "--paginate" not in call]

    def __call__(self, *args: str, **kwargs) -> str:
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp"):
            endpoint = args[3]
            if endpoint == f"repos/{REPO}/pulls/{PR_NUMBER}/comments":
                return json.dumps([[_review_row()]])
            if endpoint == f"repos/{REPO}/issues/{PR_NUMBER}/comments":
                return json.dumps([[_issue_row()]])
        if args[:3] == ("api", "--method", "PATCH"):
            endpoint = args[3]
            assert args[4:6] == ("--input", "-")
            body = json.loads(kwargs["input_text"])["body"]
            if endpoint == ISSUE_ENDPOINT:
                return json.dumps(_issue_row(body))
            if endpoint == REVIEW_ENDPOINT:
                return json.dumps(_review_row(body))
        if args[:3] == ("api", "--method", "DELETE"):
            return ""
        if args[:2] == ("api", "graphql"):
            return json.dumps({"data": {}})
        raise AssertionError(f"unexpected gh call: {args!r}")


class CommentCollisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = CollisionGitHub()
        patcher = patch.object(github_ops, "_gh", self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_only_write(self, method: str, endpoint: str) -> tuple:
        self.assertEqual(len(self.gh.writes), 1, self.gh.writes)
        call = self.gh.writes[0]
        self.assertIn(method, call)
        self.assertIn(endpoint, call)
        other = REVIEW_ENDPOINT if endpoint == ISSUE_ENDPOINT \
            else ISSUE_ENDPOINT
        self.assertNotIn(other, call)
        return call

    def test_update_with_thread_id_targets_owned_issue_comment(self) -> None:
        record = github_ops.update_discussion_comment(
            REPO, PR_NUMBER, SHARED_ID, "updated issue body",
            thread_id="issue-thread-42")
        self._assert_only_write("PATCH", ISSUE_ENDPOINT)
        self.assertEqual(record["id"], SHARED_ID)
        self.assertEqual(record["thread_id"], "issue-thread-42")
        self.assertFalse(record["is_review"])
        self.assertEqual(record["body"], "updated issue body")

    def test_update_rejects_ambiguous_collision_without_thread_id(self) -> None:
        with self.assertRaises(github_ops.GithubError):
            github_ops.update_discussion_comment(
                REPO, PR_NUMBER, SHARED_ID, "must not write")
        self.assertEqual(self.gh.writes, [])

    def test_delete_with_thread_id_targets_owned_issue_comment(self) -> None:
        result = github_ops.delete_discussion_comment(
            REPO, PR_NUMBER, SHARED_ID, thread_id="issue-thread-42")
        self._assert_only_write("DELETE", ISSUE_ENDPOINT)
        self.assertIsNone(result)

    def test_delete_rejects_ambiguous_collision_without_thread_id(self) -> None:
        with self.assertRaises(github_ops.GithubError):
            github_ops.delete_discussion_comment(
                REPO, PR_NUMBER, SHARED_ID)
        self.assertEqual(self.gh.writes, [])

    def test_hide_with_thread_id_targets_owned_issue_comment(self) -> None:
        record = github_ops.hide_discussion_comment(
            REPO, PR_NUMBER, SHARED_ID, hidden=True,
            thread_id="issue-thread-42")
        call = self._assert_only_write("graphql", "api")
        self.assertIn(f"id={ISSUE_NODE_ID}", call)
        self.assertNotIn(f"id={REVIEW_NODE_ID}", call)
        self.assertEqual(record["id"], SHARED_ID)
        self.assertEqual(record["thread_id"], "issue-thread-42")
        self.assertFalse(record["is_review"])
        self.assertTrue(record["hidden"])

    def test_hide_rejects_ambiguous_collision_without_thread_id(self) -> None:
        with self.assertRaises(github_ops.GithubError):
            github_ops.hide_discussion_comment(
                REPO, PR_NUMBER, SHARED_ID, hidden=True)
        self.assertEqual(self.gh.writes, [])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
