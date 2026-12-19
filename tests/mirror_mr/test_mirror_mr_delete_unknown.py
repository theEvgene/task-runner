"""Open-only retry after an uncertain DELETE must resolve from a complete list.

A failed DELETE response leaves the remote outcome unknown: the owned comment
may already be gone or may still exist.  Retrying through the public sync API
must not issue another DELETE or record ``state=deleted`` while the PR comment
listing is unreadable or ambiguously duplicates the owned comment identity.
Only a complete, unambiguous listing may resolve the retry: absent means the
lost DELETE succeeded (mark deleted without another write), still present
means retrying the DELETE is required.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                             raw_disc, raw_note, sync)
else:
    from test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                            raw_disc, raw_note, sync)

REPO = "o/r"
PR_NUMBER = 1
COMMENT_ID = 42
THREAD_ID = f"gh-thread-{COMMENT_ID}"


def owned_row() -> dict:
    return {
        "id": COMMENT_ID, "comment_id": COMMENT_ID,
        "thread_id": THREAD_ID, "body": "body",
        "path": "src/a.py", "line": 2, "side": "RIGHT",
        "commit_id": SHA, "outdated": False, "hidden": False,
        "is_review": True, "author": "mirror-fixture",
    }


class DeleteUnknownGitHub:
    """Fixture double whose first DELETE response is lost or fails."""

    def __init__(self, *, remove_on_first_failure: bool) -> None:
        self.remove_on_first_failure = remove_on_first_failure
        self.rows = [owned_row()]
        self.target_row = owned_row()
        self.listing_mode = "normal"
        self.list_calls = 0
        self.delete_calls = 0
        self.delete_args: list[tuple] = []
        self.unexpected: list[str] = []

    def list_pr_comments(self, repo: str, pr_number: int):
        del repo, pr_number
        self.list_calls += 1
        if self.listing_mode == "error":
            raise RuntimeError("simulated unreadable PR comments")
        if self.listing_mode == "non-list":
            return None
        if self.listing_mode == "ambiguous":
            return [copy.deepcopy(self.target_row),
                    copy.deepcopy(self.target_row)]
        return [copy.deepcopy(row) for row in self.rows]

    def delete_discussion_comment(self, repo: str, pr_number: int,
                                  comment_id: int, *,
                                  thread_id: str | None = None) -> None:
        self.delete_calls += 1
        self.delete_args.append(
            (repo, pr_number, int(comment_id), thread_id))
        if self.delete_calls == 1:
            if self.remove_on_first_failure:
                self._remove(int(comment_id))
            raise RuntimeError("simulated uncertain DELETE response")
        self._remove(int(comment_id))

    def _remove(self, comment_id: int) -> None:
        self.rows = [row for row in self.rows
                     if int(row["id"]) != comment_id]

    def _unexpected(self, name: str, *args, **kwargs) -> None:
        del args, kwargs
        self.unexpected.append(name)
        raise AssertionError(f"unexpected GitHub mutation: {name}")

    def create_discussion_comment(self, *args, **kwargs) -> dict:
        self._unexpected("create_discussion_comment", *args, **kwargs)

    def reply_to_discussion_comment(self, *args, **kwargs) -> dict:
        self._unexpected("reply_to_discussion_comment", *args, **kwargs)

    def update_discussion_comment(self, *args, **kwargs) -> dict:
        self._unexpected("update_discussion_comment", *args, **kwargs)

    def hide_discussion_comment(self, *args, **kwargs) -> dict:
        self._unexpected("hide_discussion_comment", *args, **kwargs)


class DeleteUnknownRecoveryTests(unittest.TestCase):
    def _raw(self) -> list:
        return [raw_disc("d1", [raw_note(
            10, "body", path="src/a.py", line=2)], resolved=True)]

    def _entity(self) -> dict:
        return active_entity(
            10, "body", comment_id=COMMENT_ID, thread_id=THREAD_ID,
            anchor={"path": "src/a.py", "line": 2})

    def _plan(self, entities: list[dict], raw: list) -> dict:
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw, mode="open-only")

    def _failed_delete(self, github: DeleteUnknownGitHub, map_path: Path,
                       raw: list) -> dict:
        entity = self._entity()
        discussions.save_map(map_path, {"version": discussions.MAP_SCHEMA,
                                        "entities": [entity]})
        plan = self._plan([entity], raw)
        self.assertEqual(plan["actions"][0]["op"], "delete")
        with self.assertRaises(Exception) as caught:
            sync.sync_discussions(
                github, REPO, PR_NUMBER, discussions.load_map(map_path),
                map_path, plan, source_revision=SHA)
        self.assertEqual(
            (caught.exception.reason, caught.exception.code,
             caught.exception.verdict),
            ("discussion-sync-partial", 3, "unknown"))
        self.assertEqual(github.delete_calls, 1)
        self.assertEqual(github.delete_args,
                         [(REPO, PR_NUMBER, COMMENT_ID, THREAD_ID)])
        saved = discussions.load_map(map_path)
        self.assertEqual(len(saved["entities"]), 1)
        pending = saved["entities"][0]
        self.assertNotEqual(pending["state"], "deleted")
        self.assertEqual(pending["github_comment_id"], COMMENT_ID)
        return saved

    def _retry(self, github: DeleteUnknownGitHub, map_path: Path,
               entities: list[dict], raw: list) -> dict:
        plan = self._plan(entities, raw)
        return sync.sync_discussions(
            github, REPO, PR_NUMBER, discussions.load_map(map_path),
            map_path, plan, source_revision=SHA)

    def _assert_blocked_without_write(self, github: DeleteUnknownGitHub,
                                      map_path: Path, raw: list,
                                      before_map: dict,
                                      before_rows: list[dict]) -> None:
        with self.assertRaises(Exception) as caught:
            self._retry(github, map_path, before_map["entities"], raw)
        self.assertEqual(
            (caught.exception.code, caught.exception.verdict), (3, "unknown"))
        self.assertEqual(github.delete_calls, 1)
        self.assertEqual(github.delete_args,
                         [(REPO, PR_NUMBER, COMMENT_ID, THREAD_ID)])
        self.assertEqual(github.unexpected, [])
        self.assertEqual(github.rows, before_rows)
        after = discussions.load_map(map_path)
        self.assertEqual(after, before_map)
        entity = after["entities"][0]
        self.assertNotEqual(entity["state"], "deleted")
        self.assertEqual(entity["github_comment_id"], COMMENT_ID)

    def test_unreadable_listing_blocks_delete_retry_until_complete_listing(
            self) -> None:
        raw = self._raw()
        github = DeleteUnknownGitHub(remove_on_first_failure=True)
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            self._failed_delete(github, map_path, raw)
            before_map = discussions.load_map(map_path)
            before_rows = copy.deepcopy(github.rows)
            self.assertEqual(before_rows, [])
            self.assertEqual(before_map["entities"][0]["state"], "active")

            for listing_mode in ("error", "non-list"):
                with self.subTest(listing_mode=listing_mode):
                    github.listing_mode = listing_mode
                    self._assert_blocked_without_write(
                        github, map_path, raw, before_map, before_rows)

            github.listing_mode = "normal"
            self._retry(github, map_path, before_map["entities"], raw)
            self.assertEqual(github.delete_calls, 1)
            self.assertEqual(github.delete_args,
                             [(REPO, PR_NUMBER, COMMENT_ID, THREAD_ID)])
            self.assertEqual(github.unexpected, [])
            self.assertEqual(github.rows, [])
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(final["state"], "deleted")
            self.assertEqual(final["github_comment_id"], COMMENT_ID)

    def test_ambiguous_listing_blocks_delete_retry_until_complete_listing(
            self) -> None:
        raw = self._raw()
        github = DeleteUnknownGitHub(remove_on_first_failure=False)
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            self._failed_delete(github, map_path, raw)
            before_map = discussions.load_map(map_path)
            before_rows = copy.deepcopy(github.rows)
            self.assertEqual(before_rows, [owned_row()])
            self.assertEqual(before_map["entities"][0]["state"], "active")

            github.listing_mode = "ambiguous"
            self._assert_blocked_without_write(
                github, map_path, raw, before_map, before_rows)
            self.assertEqual(len(github.list_pr_comments(REPO, PR_NUMBER)), 2)

            github.listing_mode = "normal"
            self._retry(github, map_path, before_map["entities"], raw)
            self.assertEqual(github.delete_calls, 2)
            self.assertEqual(github.delete_args, [
                (REPO, PR_NUMBER, COMMENT_ID, THREAD_ID),
                (REPO, PR_NUMBER, COMMENT_ID, THREAD_ID),
            ])
            self.assertEqual(github.unexpected, [])
            self.assertEqual(github.rows, [])
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(final["state"], "deleted")
            self.assertEqual(final["github_comment_id"], COMMENT_ID)

    def test_retry_with_still_present_comment_deletes_once(self) -> None:
        raw = self._raw()
        github = DeleteUnknownGitHub(remove_on_first_failure=False)
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            self._failed_delete(github, map_path, raw)
            before_map = discussions.load_map(map_path)
            self.assertEqual(before_map["entities"][0]["state"], "active")
            self.assertEqual(github.rows, [owned_row()])

            self._retry(github, map_path, before_map["entities"], raw)
            self.assertEqual(github.delete_calls, 2)
            self.assertEqual(github.delete_args, [
                (REPO, PR_NUMBER, COMMENT_ID, THREAD_ID),
                (REPO, PR_NUMBER, COMMENT_ID, THREAD_ID),
            ])
            self.assertEqual(github.unexpected, [])
            self.assertEqual(github.rows, [])
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(final["state"], "deleted")
            self.assertEqual(final["github_comment_id"], COMMENT_ID)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
