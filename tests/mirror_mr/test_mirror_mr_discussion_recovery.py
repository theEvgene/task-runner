"""Recovery after a lost GitHub POST response."""

import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_mirror_mr_discussions import SHA, discussions, raw_disc, raw_note, sync
else:
    from test_mirror_mr_discussions import SHA, discussions, raw_disc, raw_note, sync


class LostResponseGitHub:
    def __init__(self, map_path, *, lose_root=False, lose_reply=False):
        self.map_path = map_path
        self.lose = {"root": lose_root, "reply": lose_reply}
        self.next_id, self.comments = 1000, []
        self.create_calls = self.reply_calls = self.update_calls = 0
        self.intent_seen = []

    def _observe(self):
        data = discussions.load_map(self.map_path)
        self.intent_seen.append(any(
            row.get(discussions.POST_INTENT_FIELD)
            for row in data.get("entities", [])))

    def list_pr_comments(self, repo, pr_number):
        return [dict(row) for row in self.comments]

    def _comment(self, body, *, path=None, line=None, commit_id=None,
                 outdated=False, thread_id=None, in_reply_to_id=None,
                 is_review=None, side=None):
        self.next_id += 1
        review = bool(path and line) if is_review is None else is_review
        if side is None:
            side = "RIGHT" if review else None
        row = {
            "id": self.next_id, "comment_id": self.next_id,
            "thread_id": thread_id or (
                f"gh-thread-{self.next_id}" if review
                else f"issue-thread-{self.next_id}"),
            "body": body, "path": path, "line": line, "side": side,
            "commit_id": commit_id,
            "outdated": bool(outdated), "is_review": review,
            "in_reply_to_id": in_reply_to_id,
        }
        self.comments.append(row)
        return row

    def create_discussion_comment(self, repo, pr_number, body, *, path=None,
                                  line=None, commit_id=None, outdated=False,
                                  side="RIGHT"):
        self.create_calls += 1
        self._observe()
        row = self._comment(body, path=path, line=line, commit_id=commit_id,
                            outdated=outdated, side=side)
        if self.lose["root"]:
            self.lose["root"] = False
            raise RuntimeError("simulated lost root response")
        return dict(row)

    def reply_to_discussion_comment(self, repo, pr_number, thread_id,
                                    parent_comment_id, body):
        self.reply_calls += 1
        self._observe()
        parent = next(row for row in self.comments
                      if row["id"] == int(parent_comment_id))
        if str(thread_id).startswith("gh-thread-"):
            row = self._comment(
                body, path=parent["path"], line=parent["line"],
                side=parent.get("side"),
                commit_id=parent["commit_id"],
                outdated=parent["outdated"], thread_id=str(thread_id),
                in_reply_to_id=int(parent_comment_id), is_review=True)
        else:
            row = self._comment(body, is_review=False)
        if self.lose["reply"]:
            self.lose["reply"] = False
            raise RuntimeError("simulated lost reply response")
        return dict(row)

    def update_discussion_comment(self, repo, pr_number, comment_id, body, *,
                                  path=None, line=None, commit_id=None,
                                  outdated=False, thread_id=None):
        self.update_calls += 1
        row = next(item for item in self.comments
                   if item["id"] == int(comment_id))
        row.update(body=body, outdated=bool(outdated))
        if row.get("is_review"):
            for key, value in (("path", path), ("line", line),
                               ("commit_id", commit_id)):
                if value is not None:
                    row[key] = value
        return dict(row)


class LostResponseRecoveryTests(unittest.TestCase):
    def _plan(self, entities, raw):
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=1, source_revision=SHA, discussions=raw)

    def _sync(self, github, map_path, entities, raw):
        return sync.sync_discussions(
            github, "o/r", 1, {}, map_path, self._plan(entities, raw),
            source_revision=SHA)

    def test_lost_root_post_response_recovers_same_comment_without_duplicate(self) -> None:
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
            self.assertEqual(github.intent_seen, [True])
            self.assertEqual((github.create_calls, len(github.comments)),
                             (1, 1))
            saved = discussions.load_map(map_path)
            self.assertEqual(len(saved["entities"]), 1)
            pending = saved["entities"][0]
            self.assertEqual((pending["state"], pending["github_comment_id"]),
                             ("pending", None))
            self.assertEqual(
                pending["post_intent"]["rendered_hash"],
                discussions.content_hash(github.comments[0]["body"]))
            self.assertIn(pending["mirror_id"], github.comments[0]["body"])
            github._comment("root body", path="src/a.py", line=2, commit_id=SHA)
            self._sync(github, map_path, saved["entities"], raw)
            self.assertEqual((github.create_calls, github.update_calls,
                              len(github.comments)), (1, 0, 2))
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (final["state"], final["github_comment_id"],
                 final["github_thread_id"]),
                ("active", 1001, "gh-thread-1001"))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final)

    def test_lost_reply_post_response_recovers_same_reply_without_duplicate(self) -> None:
        raw = [raw_disc("d1", [
            raw_note(10, "root body"), raw_note(11, "reply body")])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_reply=True)
            with self.assertRaises(Exception) as caught:
                self._sync(github, map_path, [], raw)
            self.assertEqual((caught.exception.reason,
                              caught.exception.code),
                             ("discussion-sync-partial", 3))
            self.assertEqual(github.intent_seen, [True, True])
            self.assertEqual((github.create_calls, github.reply_calls,
                              len(github.comments)), (1, 1, 2))
            saved = discussions.load_map(map_path)
            by_note = {row["gitlab_note_id"]: row
                       for row in saved["entities"]}
            self.assertEqual(set(by_note), {10, 11})
            self.assertEqual((by_note[10]["state"],
                              by_note[10]["github_comment_id"]),
                             ("active", 1001))
            self.assertEqual((by_note[11]["state"],
                              by_note[11]["github_comment_id"]),
                             ("pending", None))
            intent = by_note[11]["post_intent"]
            self.assertEqual((intent["parent_comment_id"],
                              intent["parent_thread_id"]),
                             (1001, "issue-thread-1001"))
            self._sync(github, map_path, saved["entities"], raw)
            self.assertEqual((github.create_calls, github.reply_calls,
                              github.update_calls, len(github.comments)),
                             (1, 1, 0, 2))
            final = {row["gitlab_note_id"]: row for row in
                     discussions.load_map(map_path)["entities"]}
            self.assertEqual(
                (final[11]["state"], final[11]["github_comment_id"],
                 final[11]["github_thread_id"]),
                ("active", 1002, "issue-thread-1001"))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final[11])
