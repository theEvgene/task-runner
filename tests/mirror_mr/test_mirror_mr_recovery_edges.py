"""Recovery edge cases after a lost GitHub POST response."""

import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_mirror_mr_discussion_recovery import LostResponseGitHub
    from .test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                             raw_note, sync)
else:
    from test_mirror_mr_discussion_recovery import LostResponseGitHub
    from test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                            raw_note, sync)


class LostResponseRecoveryEdgeTests(unittest.TestCase):
    def _plan(self, entities, raw):
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=1, source_revision=SHA, discussions=raw)

    def _sync(self, github, map_path, entities, raw):
        return sync.sync_discussions(
            github, "o/r", 1, {}, map_path, self._plan(entities, raw),
            source_revision=SHA)

    def _snapshot(self, github):
        return [dict(row) for row in github.comments]

    def test_unreadable_list_after_lost_post_keeps_intent_without_duplicate(
            self) -> None:
        raw = [raw_disc("d1", [raw_note(
            10, "root body", path="src/a.py", line=2)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_root=True)
            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, [], raw)
            self.assertEqual((caught.exception.reason,
                              caught.exception.code),
                             ("discussion-sync-partial", 3))
            saved = discussions.load_map(map_path)
            pending = saved["entities"][0]
            intent = pending["post_intent"]
            mirror_id = pending["mirror_id"]
            self.assertEqual((github.create_calls, len(github.comments)),
                             (1, 1))
            github._comment(
                "unrelated human note", path="src/a.py", line=2,
                commit_id=SHA)
            before = self._snapshot(github)
            readable_list = github.list_pr_comments

            def unreadable(repo, pr_number):
                raise RuntimeError("simulated unreadable PR comments")

            github.list_pr_comments = unreadable
            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, saved["entities"], raw)
            self.assertEqual(
                (caught.exception.reason, caught.exception.code,
                 caught.exception.verdict),
                ("discussion-recovery-read-failed", 3, "unknown"))
            self.assertEqual(
                (github.create_calls, github.reply_calls,
                 github.update_calls, len(github.comments)),
                (1, 0, 0, 2))
            self.assertEqual(github.comments, before)
            unchanged = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (unchanged["state"], unchanged["github_comment_id"],
                 unchanged["mirror_id"], unchanged["post_intent"]),
                ("pending", None, mirror_id, intent))

            github.list_pr_comments = readable_list
            self._sync(github, map_path, [unchanged], raw)
            self.assertEqual(
                (github.create_calls, github.reply_calls,
                 github.update_calls, len(github.comments)),
                (1, 0, 0, 2))
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (final["state"], final["github_comment_id"],
                 final["github_thread_id"]),
                ("active", 1001, "gh-thread-1001"))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final)
            self.assertEqual(github.comments[1], before[1])

    def test_ambiguous_recovery_matches_refuse_without_any_mutation(
            self) -> None:
        raw = [raw_disc("d1", [raw_note(
            10, "root body", path="src/a.py", line=2)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_root=True)
            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, [], raw)
            self.assertEqual((caught.exception.reason,
                              caught.exception.code),
                             ("discussion-sync-partial", 3))
            saved = discussions.load_map(map_path)
            intent = saved["entities"][0]["post_intent"]
            github._comment(
                "unrelated human note", path="src/a.py", line=2,
                commit_id=SHA)
            github._comment(
                github.comments[0]["body"], path="src/a.py", line=2,
                commit_id=SHA)
            before = self._snapshot(github)
            self.assertEqual(len(before), 3)

            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, saved["entities"], raw)
            self.assertEqual(
                (caught.exception.reason, caught.exception.code,
                 caught.exception.verdict),
                ("discussion-recovery-ambiguous", 3, "unknown"))
            self.assertIn("1001, 1003", caught.exception.detail)
            self.assertEqual(
                (github.create_calls, github.reply_calls,
                 github.update_calls, len(github.comments)),
                (1, 0, 0, 3))
            self.assertEqual(github.comments, before)

            after = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (after["state"], after["github_comment_id"],
                 after["post_intent"]),
                ("pending", None, intent))

    def test_retry_with_changed_source_body_updates_recovered_comment_only(
            self) -> None:
        old_raw = [raw_disc("d1", [raw_note(
            10, "old root body", path="src/a.py", line=2)])]
        new_raw = [raw_disc("d1", [raw_note(
            10, "new root body", path="src/a.py", line=2)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_root=True)
            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, [], old_raw)
            self.assertEqual((caught.exception.reason,
                              caught.exception.code),
                             ("discussion-sync-partial", 3))
            saved = discussions.load_map(map_path)
            pending = saved["entities"][0]
            old_rendered_hash = pending["post_intent"]["rendered_hash"]
            mirror_id = pending["mirror_id"]
            foreign = github._comment(
                "new root body", path="src/a.py", line=2, commit_id=SHA)
            foreign_before = dict(foreign)
            self.assertEqual(len(github.comments), 2)

            self._sync(github, map_path, saved["entities"], new_raw)
            self.assertEqual(
                (github.create_calls, github.reply_calls,
                 github.update_calls, len(github.comments)),
                (1, 0, 1, 2))
            recovered = github.comments[0]
            self.assertEqual(recovered["id"], 1001)
            self.assertEqual(
                recovered["body"],
                f"new root body\n\n<!-- mirror-mr:{mirror_id} -->")
            self.assertNotEqual(
                discussions.content_hash(recovered["body"]),
                old_rendered_hash)
            self.assertEqual(github.comments[1], foreign_before)

            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (final["state"], final["github_comment_id"],
                 final["github_thread_id"]),
                ("active", 1001, "gh-thread-1001"))
            self.assertEqual(final["content_hash"],
                             discussions.content_hash("new root body"))
            self.assertEqual(final["rendered_hash"],
                             discussions.content_hash(recovered["body"]))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final)


if __name__ == "__main__":
    unittest.main()
