"""Regression: hidden copy cleanup when the source note disappears.

A closed copy is hidden in ``review`` mode.  If the source note is then
removed from GitLab and the mode switches to ``open-only``, the hidden owned
copy must be deleted, foreign comments must stay untouched, and replaying the
same cleanup must be a no-op.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                             raw_note, sync)
else:
    from test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                            raw_note, sync)


def entity(note_id: int = 10, body: str = "body", *,
           state: str = "active", comment_id: int | None = 1001) -> dict:
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": "d1",
        "gitlab_note_id": note_id, "github_pr_number": 1,
        "github_thread_id": f"issue-thread-{comment_id}"
        if comment_id is not None else None,
        "github_comment_id": comment_id,
        "content_hash": discussions.content_hash(body),
        "source_revision": SHA, "last_synced_at": "2026-01-01T00:00:00+00:00",
        "state": state, "is_root": True, "anchor": None,
        "outdated": False, "rendered_hash": None,
    }


class CleanupGitHub:
    def __init__(self, comments: dict[int, dict]) -> None:
        self.comments = {int(key): dict(value)
                         for key, value in comments.items()}
        self.hide_calls: list[tuple[int, bool]] = []
        self.delete_calls: list[tuple[int, int]] = []

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        return [dict(row) for _, row in sorted(self.comments.items())]

    def hide_discussion_comment(self, repo: str, pr_number: int,
                                comment_id: int, hidden: bool = True, *,
                                thread_id: str | None = None) -> dict:
        self.hide_calls.append((int(comment_id), bool(hidden)))
        row = self.comments[int(comment_id)]
        row["hidden"] = bool(hidden)
        return dict(row)

    def delete_discussion_comment(self, repo: str, pr_number: int,
                                  comment_id: int, *,
                                  thread_id: str | None = None) -> None:
        self.delete_calls.append((int(comment_id), int(pr_number)))
        self.comments.pop(int(comment_id), None)


def comment(comment_id: int, body: str, *, hidden: bool = False) -> dict:
    return {
        "id": comment_id, "comment_id": comment_id,
        "thread_id": f"issue-thread-{comment_id}",
        "body": body, "path": None, "line": None,
        "outdated": False, "hidden": hidden, "is_review": False,
        "author": "local-reviewer",
    }


class HiddenSourceMissingCleanupTests(unittest.TestCase):
    def plan(self, entities: list[dict], raw: list, *, mode: str) -> dict:
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=1, source_revision=SHA, discussions=raw,
            mode=mode)

    def test_hidden_copy_missing_source_is_deleted_only_in_open_only(self) -> None:
        hidden = entity(state="hidden")
        open_plan = self.plan([hidden], [], mode="open-only")
        action = open_plan["actions"][0]
        self.assertEqual(action["op"], "delete")
        self.assertEqual(action["reason"], "source-missing")
        self.assertEqual(action["target_state"], "deleted")
        self.assertEqual(open_plan["counts"]["delete"], 1)

        review_plan = self.plan([hidden], [], mode="review")
        review_action = review_plan["actions"][0]
        self.assertEqual(review_action["op"], "noop")
        self.assertEqual(review_action["reason"], "already-closed")
        self.assertEqual(review_plan["counts"]["delete"], 0)
        self.assertEqual(review_plan["counts"]["hide"], 0)

    def test_hidden_entity_without_owned_comment_id_is_not_deleted(self) -> None:
        open_plan = self.plan([entity(state="hidden", comment_id=None)], [],
                              mode="open-only")
        self.assertEqual(open_plan["actions"][0]["op"], "noop")
        self.assertEqual(open_plan["actions"][0]["reason"], "already-closed")
        self.assertEqual(open_plan["counts"]["delete"], 0)

    def test_review_hide_then_source_removed_open_only_delete_and_replay(self) -> None:
        owned_body = "mirrored body"
        foreign_body = "local unreviewed comment"
        initial = entity(body=owned_body)
        closed = [raw_disc("d1", [raw_note(10, owned_body)], resolved=True)]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            discussions.save_map(
                map_path, {"version": discussions.MAP_SCHEMA,
                           "entities": [initial]})
            github = CleanupGitHub({
                1001: comment(1001, owned_body),
                9999: comment(9999, foreign_body),
            })
            foreign_before = dict(github.comments[9999])

            review_plan = self.plan([initial], closed, mode="review")
            self.assertEqual(review_plan["actions"][0]["op"], "hide")
            sync.sync_discussions(
                github, "o/r", 1, discussions.load_map(map_path), map_path,
                review_plan, source_revision=SHA)
            self.assertEqual(github.hide_calls, [(1001, True)])
            self.assertEqual(github.delete_calls, [])
            hidden_map = discussions.load_map(map_path)
            self.assertEqual(hidden_map["entities"][0]["state"], "hidden")
            self.assertEqual(github.comments[9999], foreign_before)

            # Source note disappears; switching to open-only removes the
            # hidden owned copy instead of leaving it in the map as closed.
            cleanup_plan = self.plan(hidden_map["entities"], [],
                                     mode="open-only")
            self.assertEqual(cleanup_plan["actions"][0]["op"], "delete")
            result = sync.sync_discussions(
                github, "o/r", 1, hidden_map, map_path, cleanup_plan,
                source_revision=SHA)
            self.assertEqual(github.delete_calls, [(1001, 1)])
            self.assertEqual(github.comments, {9999: foreign_before})
            self.assertEqual(result["localPreserved"], 1)
            deleted_map = discussions.load_map(map_path)
            self.assertEqual(deleted_map["entities"][0]["state"], "deleted")

            # Replaying the same cleanup is a no-op and keeps the foreign
            # comment byte-identical without another delete call.
            replay_plan = self.plan(deleted_map["entities"], [],
                                    mode="open-only")
            self.assertEqual([item["op"] for item in replay_plan["actions"]],
                             ["noop"])
            self.assertEqual(replay_plan["actions"][0]["reason"],
                             "already-closed")
            replay = sync.sync_discussions(
                github, "o/r", 1, deleted_map, map_path, replay_plan,
                source_revision=SHA)
            self.assertEqual(github.delete_calls, [(1001, 1)])
            self.assertEqual(github.hide_calls, [(1001, True)])
            self.assertEqual(github.comments, {9999: foreign_before})
            self.assertEqual(replay["localPreserved"], 1)
            self.assertEqual(
                discussions.load_map(map_path)["entities"][0]["state"],
                "deleted")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
