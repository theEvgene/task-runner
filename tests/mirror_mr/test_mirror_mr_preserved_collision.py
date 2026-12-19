"""Regression: localPreserved must distinguish review and issue IDs.

GitHub review and issue comments have separate numeric ID namespaces, so a
mapped review comment and an unrelated issue comment (or the reverse) can
share the same numeric ID.  Counting preserved local comments by numeric ID
alone hides the foreign comment from ``localPreserved``.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_mirror_mr_discussions import (SHA, active_entity,
                                             discussions, raw_disc, raw_note,
                                             sync)
else:
    from test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                            raw_disc, raw_note, sync)

SHARED_ID = 42


def comment(comment_id: int, body: str, *, is_review: bool) -> dict:
    prefix = "gh" if is_review else "issue"
    return {
        "id": comment_id,
        "comment_id": comment_id,
        "thread_id": f"{prefix}-thread-{comment_id}",
        "body": body,
        "path": "src/app.py" if is_review else None,
        "line": 7 if is_review else None,
        "side": "RIGHT" if is_review else None,
        "commit_id": SHA if is_review else None,
        "outdated": False,
        "hidden": False,
        "is_review": is_review,
        "author": "foreign-reviewer" if is_review else "foreign-issue-author",
    }


class PreservedCollisionGitHub:
    """Read-only GitHub double keeping one numeric ID on two endpoints."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = [copy.deepcopy(row) for row in rows]
        self.mutations: list[tuple] = []

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        return [copy.deepcopy(row) for row in self.rows]

    def _unexpected(self, name: str, *args, **kwargs) -> None:
        self.mutations.append((name, args, kwargs))
        raise AssertionError(f"unexpected GitHub mutation: {name}")

    def update_discussion_comment(self, *args, **kwargs) -> None:
        self._unexpected("update_discussion_comment", *args, **kwargs)

    def delete_discussion_comment(self, *args, **kwargs) -> None:
        self._unexpected("delete_discussion_comment", *args, **kwargs)

    def hide_discussion_comment(self, *args, **kwargs) -> None:
        self._unexpected("hide_discussion_comment", *args, **kwargs)

    def create_discussion_comment(self, *args, **kwargs) -> None:
        self._unexpected("create_discussion_comment", *args, **kwargs)

    def reply_to_discussion_comment(self, *args, **kwargs) -> None:
        self._unexpected("reply_to_discussion_comment", *args, **kwargs)


class PreservedCollisionTests(unittest.TestCase):
    def sync_case(self, *, mapped_review: bool) -> tuple:
        mapped_body = "mapped review body" if mapped_review \
            else "mapped issue body"
        foreign_body = "foreign issue body" if mapped_review \
            else "foreign review body"
        prefix = "gh" if mapped_review else "issue"
        mapped = active_entity(
            10, mapped_body, comment_id=SHARED_ID,
            thread_id=f"{prefix}-thread-{SHARED_ID}",
        )
        mapped_row = comment(SHARED_ID, mapped_body, is_review=mapped_review)
        foreign_row = comment(SHARED_ID, foreign_body,
                              is_review=not mapped_review)
        github = PreservedCollisionGitHub([mapped_row, foreign_row])
        original_rows = copy.deepcopy(github.rows)
        raw = [raw_disc("d1", [raw_note(10, mapped_body)])]
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": [mapped]},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=raw, mode="open-only",
        )
        self.assertEqual(plan["actions"][0]["op"], "noop")
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            discussions.save_map(map_path, {
                "version": discussions.MAP_SCHEMA, "entities": [mapped],
            })
            result = sync.sync_discussions(
                github, "o/r", 1, discussions.load_map(map_path), map_path,
                plan, source_revision=SHA,
            )
            saved = discussions.load_map(map_path)
        return result, github, saved, original_rows

    def assert_foreign_preserved(self, github: PreservedCollisionGitHub,
                                 original_rows: list[dict]) -> None:
        self.assertEqual(github.mutations, [])
        self.assertEqual(github.rows, original_rows)
        foreign_row = next(row for row in original_rows
                           if row["is_review"] != original_rows[0]["is_review"])
        self.assertIn(foreign_row, github.rows)

    def test_mapped_review_does_not_hide_colliding_issue(self) -> None:
        result, github, saved, original_rows = self.sync_case(
            mapped_review=True)
        self.assertEqual(result["localPreserved"], 1)
        self.assert_foreign_preserved(github, original_rows)
        self.assertEqual(saved["entities"][0]["github_comment_id"], SHARED_ID)
        self.assertEqual(saved["entities"][0]["github_thread_id"],
                         f"gh-thread-{SHARED_ID}")

    def test_mapped_issue_does_not_hide_colliding_review(self) -> None:
        result, github, saved, original_rows = self.sync_case(
            mapped_review=False)
        self.assertEqual(result["localPreserved"], 1)
        self.assert_foreign_preserved(github, original_rows)
        self.assertEqual(saved["entities"][0]["github_comment_id"], SHARED_ID)
        self.assertEqual(saved["entities"][0]["github_thread_id"],
                         f"issue-thread-{SHARED_ID}")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
