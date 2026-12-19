"""Lost DELETE response recovery must stay inside the issue namespace.

A successful issue-comment DELETE whose response is lost leaves the mapped
entity ``active``.  Recovery must verify the owned issue comment is gone,
mark the entity ``deleted``, and continue the next planned action.  A review
comment that still has the same numeric ID 11 lives in a separate GitHub ID
namespace: it is foreign, must survive byte-identical, and must never receive
a DELETE.  Replaying the converged plan must not repeat the DELETE or any
other write.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_delete_replay", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

if __package__:
    from .test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                             raw_note, sync)
else:
    from test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                            raw_note, sync)

REPO = "o/r"
PR_NUMBER = 1
OWNED_NOTE = 10
NEXT_NOTE = 20
SHARED_ID = 11
NEXT_COMMENT_ID = 30
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/{PR_NUMBER}/comments"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/{PR_NUMBER}/comments"
DELETE_ISSUE_11 = f"repos/{REPO}/issues/comments/{SHARED_ID}"


def _review_row() -> dict:
    return {
        "id": SHARED_ID,
        "node_id": "PRRC_fixture_11",
        "body": "local reviewer note",
        "path": "src/local.py",
        "line": 7,
        "side": "RIGHT",
        "commit_id": SHA,
        "outdated": False,
        "user": {"login": "local-reviewer"},
    }


def _issue_row() -> dict:
    return {
        "id": SHARED_ID,
        "node_id": "IC_fixture_11",
        "body": "owned body",
        "user": {"login": "mirror-fixture"},
        "outdated": False,
    }


def _mapped_entity() -> dict:
    return {
        "gitlab_mr_iid": 7,
        "gitlab_discussion_id": "d-closed",
        "gitlab_note_id": OWNED_NOTE,
        "github_pr_number": PR_NUMBER,
        "github_thread_id": f"issue-thread-{SHARED_ID}",
        "github_comment_id": SHARED_ID,
        "content_hash": discussions.content_hash("owned body"),
        "source_revision": SHA,
        "last_synced_at": "2026-01-01T00:00:00+00:00",
        "state": "active",
        "is_root": True,
        "anchor": None,
        "outdated": False,
        "rendered_hash": None,
    }


class FakeGhServer:
    """Production ``_gh`` double holding both comment endpoints.

    The first DELETE of issue comment 11 removes the row and then raises to
    model a successful remote mutation whose response was lost.
    """

    def __init__(self) -> None:
        self.review = [_review_row()]
        self.issue = [_issue_row()]
        self.next_id = NEXT_COMMENT_ID
        self.writes: list[tuple] = []
        self.calls: list[tuple] = []

    def _payload(self, endpoint: str) -> str:
        if endpoint == REVIEW_ENDPOINT:
            return json.dumps([self.review])
        if endpoint == ISSUE_ENDPOINT:
            return json.dumps([self.issue])
        raise AssertionError(f"unexpected list endpoint: {endpoint!r}")

    def _body(self, args: tuple, kwargs: dict) -> str:
        if args[4:6] != ("--input", "-"):
            raise AssertionError(f"missing stdin input flag: {args!r}")
        payload = json.loads(kwargs.get("input_text") or "{}")
        if not isinstance(payload, dict) or not isinstance(payload.get("body"), str):
            raise AssertionError(f"missing body field: {payload!r}")
        return payload["body"]

    def __call__(self, *args: str, **kwargs) -> str:
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp"):
            return self._payload(args[3])
        if args[:3] == ("api", "--method", "DELETE"):
            endpoint = args[3]
            self.writes.append(("DELETE", endpoint))
            if endpoint == DELETE_ISSUE_11:
                removed = [row for row in self.issue
                           if row.get("id") == SHARED_ID]
                self.issue = [row for row in self.issue
                              if row.get("id") != SHARED_ID]
                if not removed:
                    raise github_ops.GithubError("issue comment is missing")
                raise github_ops.GithubError(
                    "simulated lost DELETE response")
            if endpoint.startswith(f"repos/{REPO}/pulls/comments/"):
                comment_id = int(endpoint.rsplit("/", 1)[1])
                self.review = [row for row in self.review
                               if row.get("id") != comment_id]
            elif endpoint.startswith(f"repos/{REPO}/issues/comments/"):
                comment_id = int(endpoint.rsplit("/", 1)[1])
                self.issue = [row for row in self.issue
                              if row.get("id") != comment_id]
            return ""
        if args[:3] == ("api", "--method", "POST"):
            endpoint = args[3]
            body = self._body(args, kwargs)
            self.writes.append(("POST", endpoint))
            if endpoint == ISSUE_ENDPOINT:
                row = {
                    "id": self.next_id,
                    "node_id": f"IC_fixture_{self.next_id}",
                    "body": body,
                    "user": {"login": "mirror-fixture"},
                    "outdated": False,
                }
                self.next_id += 1
                self.issue.append(row)
                return json.dumps(row)
            raise AssertionError(f"unexpected POST endpoint: {endpoint!r}")
        raise AssertionError(f"unexpected gh call: {args!r}")


class LostDeleteReplayTests(unittest.TestCase):
    def _plan(self, entities: list[dict], raw: list) -> dict:
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw)

    def test_lost_issue_delete_response_replays_once_around_review_11(
            self) -> None:
        raw = [
            raw_disc("d-closed", [raw_note(OWNED_NOTE, "owned body")],
                     resolved=True),
            raw_disc("d-next", [raw_note(NEXT_NOTE, "next body")]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            discussions.save_map(map_path, {
                "version": discussions.MAP_SCHEMA,
                "entities": [_mapped_entity()],
            })
            initial_map = discussions.load_map(map_path)
            first_plan = self._plan(initial_map["entities"], raw)
            self.assertEqual([action["op"] for action in first_plan["actions"]],
                             ["delete", "create"])
            server = FakeGhServer()
            foreign_before = copy.deepcopy(server.review[0])
            with patch.object(github_ops, "_gh", server):
                with self.assertRaises(Exception) as caught:
                    sync.sync_discussions(
                        github_ops, REPO, PR_NUMBER, {}, map_path,
                        first_plan, source_revision=SHA)
                self.assertEqual(
                    (caught.exception.reason, caught.exception.code),
                    ("discussion-sync-partial", 3))
                self.assertEqual(
                    server.writes, [("DELETE", DELETE_ISSUE_11)])
                self.assertEqual(server.issue, [])
                self.assertEqual(server.review, [foreign_before])
                saved = discussions.load_map(map_path)
                self.assertEqual(
                    {row["gitlab_note_id"] for row in saved["entities"]},
                    {OWNED_NOTE})

                retry_plan = self._plan(saved["entities"], raw)
                retry_result = sync.sync_discussions(
                    github_ops, REPO, PR_NUMBER, {}, map_path,
                    retry_plan, source_revision=SHA)
                final = {row["gitlab_note_id"]: row
                         for row in discussions.load_map(map_path)["entities"]}
                self.assertEqual(set(final), {OWNED_NOTE, NEXT_NOTE})
                self.assertEqual(final[OWNED_NOTE]["state"], "deleted")
                self.assertEqual(
                    (final[NEXT_NOTE]["state"],
                     final[NEXT_NOTE]["github_comment_id"],
                     final[NEXT_NOTE]["github_thread_id"]),
                    ("active", NEXT_COMMENT_ID,
                     f"issue-thread-{NEXT_COMMENT_ID}"))
                self.assertEqual(retry_result["localPreserved"], 1)
                self.assertEqual(server.writes, [
                    ("DELETE", DELETE_ISSUE_11),
                    ("POST", ISSUE_ENDPOINT),
                ])
                self.assertEqual(server.review, [foreign_before])
                self.assertEqual([row["id"] for row in server.issue],
                                 [NEXT_COMMENT_ID])
                self.assertIn("next body", server.issue[0]["body"])

                converged = discussions.load_map(map_path)
                before_replay = copy.deepcopy(converged["entities"])
                replay_plan = self._plan(converged["entities"], raw)
                self.assertEqual(
                    [action["op"] for action in replay_plan["actions"]],
                    ["noop", "noop"])
                replay_result = sync.sync_discussions(
                    github_ops, REPO, PR_NUMBER, {}, map_path,
                    replay_plan, source_revision=SHA)
                self.assertEqual(
                    server.writes, [
                        ("DELETE", DELETE_ISSUE_11),
                        ("POST", ISSUE_ENDPOINT),
                    ])
                self.assertEqual(server.review, [foreign_before])
                self.assertEqual(
                    [row["id"] for row in server.issue],
                    [NEXT_COMMENT_ID])
                self.assertEqual(
                    discussions.load_map(map_path)["entities"],
                    before_replay)
                self.assertEqual(replay_result["localPreserved"], 1)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
