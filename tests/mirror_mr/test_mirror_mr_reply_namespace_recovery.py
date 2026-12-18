"""Issue-reply recovery must not adopt a review reply through a parent-ID match.

A pending issue reply under ``issue-thread-11`` carries a unique mirror marker.
A review reply 22 to a review root 11 can share the same marker, while a
foreign issue comment 22 lives on the other endpoint with the same numeric ID.
Recovery must ignore the review reply instead of adopting it as issue comment
22; otherwise later edits or deletes resolve ``(issue, 22)`` to the foreign
issue comment.  A genuine issue reply under the same parent remains recoverable.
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
    "production_mirror_github_ops_reply_namespace", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

if __package__:
    from .test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                             raw_disc, raw_note, sync)
else:
    from test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                            raw_disc, raw_note, sync)

REPO = "o/r"
PR_NUMBER = 1
ROOT_NOTE = 10
REPLY_NOTE = 11
ROOT_ID = 11
WRONG_REVIEW_REPLY_ID = 22
FOREIGN_ISSUE_ID = 22
OWNED_REPLY_ID = 30
VALID_REPLY_ID = 23
ROOT_BODY = "issue root body"
REPLY_BODY = "issue reply body"
MIRROR_ID = "mirror-issue-reply"
ROOT_THREAD_ID = f"issue-thread-{ROOT_ID}"
RENDERED_REPLY = f"{REPLY_BODY}\n\n<!-- mirror-mr:{MIRROR_ID} -->"
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/{PR_NUMBER}/comments"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/{PR_NUMBER}/comments"


def review_row(comment_id: int, body: str, *,
               in_reply_to_id: int | None = None) -> dict:
    row = {
        "id": comment_id, "node_id": f"PRRC_fixture_{comment_id}",
        "body": body, "path": "src/a.py", "line": 7, "side": "RIGHT",
        "commit_id": SHA, "outdated": False,
        "user": {"login": "local-reviewer"},
    }
    if in_reply_to_id is not None:
        row["in_reply_to_id"] = in_reply_to_id
    return row


def issue_row(comment_id: int, body: str, *,
              login: str = "mirror-fixture") -> dict:
    return {
        "id": comment_id, "node_id": f"IC_fixture_{comment_id}",
        "body": body, "user": {"login": login}, "outdated": False,
    }


class FakeGhServer:
    """Production ``_gh`` double holding review and issue comment endpoints."""

    def __init__(self, review: list[dict], issue: list[dict],
                 next_id: int = OWNED_REPLY_ID) -> None:
        self.review = copy.deepcopy(review)
        self.issue = copy.deepcopy(issue)
        self.next_id = next_id
        self.writes: list[tuple[str, str]] = []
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

    def _target(self, endpoint: str) -> tuple[list[dict], int]:
        for prefix, rows in (
                (f"repos/{REPO}/pulls/comments/", self.review),
                (f"repos/{REPO}/issues/comments/", self.issue)):
            if endpoint.startswith(prefix):
                return rows, int(endpoint.rsplit("/", 1)[1])
        raise AssertionError(f"unexpected comment endpoint: {endpoint!r}")

    def __call__(self, *args: str, **kwargs) -> str:
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp"):
            return self._payload(args[3])
        if args[:3] == ("api", "--method", "POST"):
            endpoint, body = args[3], self._body(args, kwargs)
            self.writes.append(("POST", endpoint))
            if endpoint != ISSUE_ENDPOINT:
                raise AssertionError(f"unexpected POST endpoint: {endpoint!r}")
            row = issue_row(self.next_id, body)
            self.next_id += 1
            self.issue.append(row)
            return json.dumps(row)
        if args[:3] in (("api", "--method", "PATCH"),
                        ("api", "--method", "DELETE")):
            method, endpoint = args[2], args[3]
            self.writes.append((method, endpoint))
            rows, comment_id = self._target(endpoint)
            row = next((item for item in rows
                        if int(item["id"]) == comment_id), None)
            if row is None:
                raise github_ops.GithubError(
                    f"PR comment {comment_id} is missing")
            if method == "DELETE":
                rows.remove(row)
                return ""
            row["body"] = self._body(args, kwargs)
            return json.dumps(row)
        raise AssertionError(f"unexpected gh call: {args!r}")

    def row(self, rows: list[dict], comment_id: int) -> dict | None:
        return next((item for item in rows
                     if int(item["id"]) == comment_id), None)


def root_entity() -> dict:
    return active_entity(
        ROOT_NOTE, ROOT_BODY, comment_id=ROOT_ID,
        thread_id=ROOT_THREAD_ID, disc_id="d1")


def pending_reply_entity() -> dict:
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": "d1",
        "gitlab_note_id": REPLY_NOTE, "github_pr_number": PR_NUMBER,
        "github_thread_id": None, "github_comment_id": None,
        "content_hash": discussions.content_hash(REPLY_BODY),
        "source_revision": SHA, "last_synced_at": None,
        "state": "pending", "is_root": False, "anchor": None,
        "outdated": False, "rendered_hash": None, "mirror_id": MIRROR_ID,
        discussions.POST_INTENT_FIELD: {
            "op": "add_reply",
            "rendered_hash": discussions.content_hash(RENDERED_REPLY),
            "anchor": None, "path": None, "line": None, "side": None,
            "commit_id": None, "outdated": False, "is_root": False,
            "parent_key": [7, "d1", ROOT_NOTE],
            "parent_comment_id": ROOT_ID,
            "parent_thread_id": ROOT_THREAD_ID,
        },
    }


def raw_reply(reply_body: str = REPLY_BODY, *, closed: bool = False) -> list:
    reply = raw_note(REPLY_NOTE, reply_body)
    if closed:
        reply["closed"] = True
    return [raw_disc("d1", [
        raw_note(ROOT_NOTE, ROOT_BODY), reply])]


class ReplyNamespaceRecoveryTests(unittest.TestCase):
    def _plan(self, entities: list[dict], raw: list) -> dict:
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw, mode="open-only")

    def _sync(self, server: FakeGhServer, map_path: Path,
              entities: list[dict], raw: list) -> dict:
        with patch.object(github_ops, "_gh", server):
            return sync.sync_discussions(
                github_ops, REPO, PR_NUMBER, {}, map_path,
                self._plan(entities, raw), source_revision=SHA)

    def _initial_map(self, map_path: Path) -> list[dict]:
        entities = [root_entity(), pending_reply_entity()]
        discussions.save_map(map_path, {
            "version": discussions.MAP_SCHEMA, "entities": entities})
        return discussions.load_map(map_path)["entities"]

    def _collision_server(self) -> FakeGhServer:
        return FakeGhServer(
            review=[
                review_row(ROOT_ID, "foreign local review root"),
                review_row(WRONG_REVIEW_REPLY_ID, RENDERED_REPLY,
                           in_reply_to_id=ROOT_ID),
            ],
            issue=[
                issue_row(ROOT_ID, ROOT_BODY),
                issue_row(FOREIGN_ISSUE_ID, "foreign issue body",
                          login="foreign-issue-author"),
            ])

    def _assert_foreign_untouched(self, server: FakeGhServer,
                                  review_before: list[dict],
                                  foreign_before: dict) -> None:
        self.assertEqual(server.review, review_before)
        self.assertEqual(server.row(server.issue, FOREIGN_ISSUE_ID),
                         foreign_before)

    def test_recovery_does_not_adopt_matching_review_reply_or_touch_foreign_issue_22(
            self) -> None:
        server = self._collision_server()
        review_before = copy.deepcopy(server.review)
        foreign_before = copy.deepcopy(
            server.row(server.issue, FOREIGN_ISSUE_ID))
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            entities = self._initial_map(map_path)
            self._sync(server, map_path, entities, raw_reply())
            saved = {row["gitlab_note_id"]: row
                     for row in discussions.load_map(map_path)["entities"]}
        reply = saved[REPLY_NOTE]
        self.assertEqual(
            (reply["state"], reply["github_comment_id"],
             reply["github_thread_id"]),
            ("active", OWNED_REPLY_ID, ROOT_THREAD_ID))
        self.assertEqual(reply["mirror_id"], MIRROR_ID)
        self.assertNotIn(discussions.POST_INTENT_FIELD, reply)
        self.assertEqual(server.writes, [("POST", ISSUE_ENDPOINT)])
        self._assert_foreign_untouched(server, review_before, foreign_before)
        self.assertEqual(
            server.row(server.issue, OWNED_REPLY_ID)["body"], RENDERED_REPLY)

    def test_recovery_edit_updates_owned_issue_reply_not_foreign_issue_22(
            self) -> None:
        server = self._collision_server()
        review_before = copy.deepcopy(server.review)
        foreign_before = copy.deepcopy(
            server.row(server.issue, FOREIGN_ISSUE_ID))
        edited_body = "edited issue reply body"
        rendered_edit = f"{edited_body}\n\n<!-- mirror-mr:{MIRROR_ID} -->"
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            entities = self._initial_map(map_path)
            self._sync(server, map_path, entities, raw_reply())
            saved = discussions.load_map(map_path)["entities"]
            self._sync(server, map_path, saved, raw_reply(edited_body))
            final = {row["gitlab_note_id"]: row
                     for row in discussions.load_map(map_path)["entities"]}
        self.assertEqual(server.writes, [
            ("POST", ISSUE_ENDPOINT),
            ("PATCH", f"repos/{REPO}/issues/comments/{OWNED_REPLY_ID}"),
        ])
        self.assertEqual(
            (final[REPLY_NOTE]["state"],
             final[REPLY_NOTE]["github_comment_id"]),
            ("active", OWNED_REPLY_ID))
        self.assertEqual(
            server.row(server.issue, OWNED_REPLY_ID)["body"], rendered_edit)
        self._assert_foreign_untouched(server, review_before, foreign_before)

    def test_recovery_delete_deletes_owned_issue_reply_not_foreign_issue_22(
            self) -> None:
        server = self._collision_server()
        review_before = copy.deepcopy(server.review)
        foreign_before = copy.deepcopy(
            server.row(server.issue, FOREIGN_ISSUE_ID))
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            entities = self._initial_map(map_path)
            self._sync(server, map_path, entities, raw_reply())
            saved = discussions.load_map(map_path)["entities"]
            self._sync(server, map_path, saved, raw_reply(closed=True))
            final = {row["gitlab_note_id"]: row
                     for row in discussions.load_map(map_path)["entities"]}
        self.assertEqual(server.writes, [
            ("POST", ISSUE_ENDPOINT),
            ("DELETE", f"repos/{REPO}/issues/comments/{OWNED_REPLY_ID}"),
        ])
        self.assertEqual(
            (final[REPLY_NOTE]["state"],
             final[REPLY_NOTE]["github_comment_id"]),
            ("deleted", OWNED_REPLY_ID))
        self.assertIsNone(server.row(server.issue, OWNED_REPLY_ID))
        self._assert_foreign_untouched(server, review_before, foreign_before)

    def test_valid_issue_reply_recovery_control_adopts_and_mutates_owned_reply(
            self) -> None:
        server = FakeGhServer(
            review=[
                review_row(ROOT_ID, "foreign local review root"),
                review_row(WRONG_REVIEW_REPLY_ID, "foreign review reply",
                           in_reply_to_id=ROOT_ID),
            ],
            issue=[
                issue_row(ROOT_ID, ROOT_BODY),
                issue_row(FOREIGN_ISSUE_ID, "foreign issue body",
                          login="foreign-issue-author"),
                issue_row(VALID_REPLY_ID, RENDERED_REPLY),
            ])
        review_before = copy.deepcopy(server.review)
        foreign_before = copy.deepcopy(
            server.row(server.issue, FOREIGN_ISSUE_ID))
        edited_body = "edited valid issue reply"
        rendered_edit = f"{edited_body}\n\n<!-- mirror-mr:{MIRROR_ID} -->"
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            entities = self._initial_map(map_path)
            self._sync(server, map_path, entities, raw_reply())
            recovered = discussions.load_map(map_path)["entities"]
            by_note = {row["gitlab_note_id"]: row for row in recovered}
            self.assertEqual(
                (by_note[REPLY_NOTE]["state"],
                 by_note[REPLY_NOTE]["github_comment_id"],
                 by_note[REPLY_NOTE]["github_thread_id"]),
                ("active", VALID_REPLY_ID, ROOT_THREAD_ID))
            self.assertNotIn(discussions.POST_INTENT_FIELD,
                             by_note[REPLY_NOTE])
            self.assertEqual(server.writes, [])
            self._sync(server, map_path, recovered, raw_reply(edited_body))
            self.assertEqual(
                server.row(server.issue, VALID_REPLY_ID)["body"],
                rendered_edit)
            edited = discussions.load_map(map_path)["entities"]
            self._sync(server, map_path, edited, raw_reply(closed=True))
            deleted = {row["gitlab_note_id"]: row
                       for row in discussions.load_map(map_path)["entities"]}
        self.assertEqual(server.writes, [
            ("PATCH", f"repos/{REPO}/issues/comments/{VALID_REPLY_ID}"),
            ("DELETE", f"repos/{REPO}/issues/comments/{VALID_REPLY_ID}"),
        ])
        self.assertIsNone(server.row(server.issue, VALID_REPLY_ID))
        self.assertEqual(deleted[REPLY_NOTE]["state"], "deleted")
        self._assert_foreign_untouched(server, review_before, foreign_before)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
