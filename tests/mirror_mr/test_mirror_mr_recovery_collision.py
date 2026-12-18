"""Lost POST recovery must ignore same-numbered IDs on the other endpoint.

GitHub gives review comments and issue comments independent numeric ID
sequences, so a review comment and an issue comment can both have ID 42.
Production ``list_pr_comments`` returns both rows; recovery must adopt the
pending comment by endpoint identity instead of treating the mapped comment's
numeric ID as a collision and reposting.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_recovery_collision",
    SCRIPTS / "github_ops.py")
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
MAPPED_NOTE = 10
PENDING_NOTE = 20
SHARED_ID = 42
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/{PR_NUMBER}/comments"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/{PR_NUMBER}/comments"


def _review_row(body: str, *, path: str, line: int,
                commit_id: str = SHA, side: str = "RIGHT") -> dict:
    return {
        "id": SHARED_ID,
        "node_id": "PRRC_fixture_42",
        "body": body,
        "path": path,
        "line": line,
        "side": side,
        "commit_id": commit_id,
        "outdated": False,
        "user": {"login": "mirror-fixture"},
    }


def _issue_row(body: str) -> dict:
    return {
        "id": SHARED_ID,
        "node_id": "IC_fixture_42",
        "body": body,
        "user": {"login": "mirror-fixture"},
    }


class PageGitHub:
    """Production ``_gh`` double returning paginated endpoint responses."""

    def __init__(self, review_row: dict, issue_row: dict) -> None:
        self.payloads = {
            REVIEW_ENDPOINT: json.dumps([[review_row]]),
            ISSUE_ENDPOINT: json.dumps([[issue_row]]),
        }
        self.calls: list[tuple] = []

    def __call__(self, *args: str, **kwargs) -> str:
        del kwargs
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp") \
                and args[3] in self.payloads:
            return self.payloads[args[3]]
        raise AssertionError(f"unexpected gh call: {args!r}")


class LostPostGitHub:
    """Record the created comment, then lose the POST response."""

    def __init__(self) -> None:
        self.created: list[dict] = []

    def create_discussion_comment(self, repo, pr_number, body, *, path=None,
                                  line=None, commit_id=None, outdated=False,
                                  side="RIGHT"):
        del side
        self.created.append({
            "repo": repo, "pr_number": pr_number, "body": body,
            "path": path, "line": line, "commit_id": commit_id,
            "outdated": bool(outdated),
        })
        raise RuntimeError("simulated lost POST response")


class ProductionRecoveryAdapter:
    """Read through production comment list; forbid every write."""

    def __init__(self) -> None:
        self.create_calls = self.reply_calls = self.update_calls = 0

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        return github_ops.list_pr_comments(repo, pr_number)

    def create_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.create_calls += 1
        raise AssertionError("recovery attempted a repost")

    def reply_to_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.reply_calls += 1
        raise AssertionError("recovery attempted a reply")

    def update_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.update_calls += 1
        raise AssertionError("recovery unexpectedly updated the comment")


class RecoveryCollisionTests(unittest.TestCase):
    def _mapped_entity(self, raw: list, is_review: bool) -> dict:
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw)
        entity = next(iter(plan["work"].values()))
        entity.update({
            "github_comment_id": SHARED_ID,
            "github_thread_id": ("gh-thread-42" if is_review
                                 else "issue-thread-42"),
            "state": "active",
            "last_synced_at": "2026-01-01T00:00:00+00:00",
        })
        return entity

    def _recover(self, mapped_kind: str, pending_kind: str) -> None:
        mapped_anchor = {
            "path": "src/mapped.py", "line": 4
        } if mapped_kind == "review" else {}
        pending_anchor = {
            "path": "src/pending.py", "line": 6
        } if pending_kind == "review" else {}
        mapped_raw = raw_disc("d-mapped", [raw_note(
            MAPPED_NOTE, "mapped body", **mapped_anchor)])
        pending_raw = raw_disc("d-pending", [raw_note(
            PENDING_NOTE, "pending body", **pending_anchor)])
        raw = [mapped_raw, pending_raw]
        initial = [self._mapped_entity(
            [mapped_raw], mapped_kind == "review")]
        lost = LostPostGitHub()
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": initial},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw)
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            with self.assertRaises(Exception) as caught:
                sync.sync_discussions(
                    lost, REPO, PR_NUMBER, {}, map_path, plan,
                    source_revision=SHA)
            self.assertEqual(
                (caught.exception.reason, caught.exception.code),
                ("discussion-sync-partial", 3))
            self.assertEqual(len(lost.created), 1)
            created = lost.created[0]
            self.assertEqual((created["repo"], created["pr_number"]),
                             (REPO, PR_NUMBER))
            saved = discussions.load_map(map_path)
            by_note = {row["gitlab_note_id"]: row
                       for row in saved["entities"]}
            self.assertEqual(
                (by_note[MAPPED_NOTE]["state"],
                 by_note[MAPPED_NOTE]["github_comment_id"]),
                ("active", SHARED_ID))
            pending = by_note[PENDING_NOTE]
            self.assertEqual((pending["state"], pending["github_comment_id"]),
                             ("pending", None))
            self.assertEqual(pending["post_intent"]["rendered_hash"],
                             discussions.content_hash(created["body"]))

            if mapped_kind == "review":
                review_row = _review_row(
                    "mapped body", path="src/mapped.py", line=4)
                issue_row = _issue_row(created["body"])
            else:
                review_row = _review_row(
                    created["body"], path=created["path"],
                    line=created["line"], commit_id=created["commit_id"])
                issue_row = _issue_row("mapped body")
            page_gh = PageGitHub(review_row, issue_row)
            adapter = ProductionRecoveryAdapter()
            recovery_plan = discussions.plan_discussion_sync(
                {"version": discussions.MAP_SCHEMA,
                 "entities": saved["entities"]},
                mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
                discussions=raw)
            with patch.object(github_ops, "_gh", page_gh):
                sync.sync_discussions(
                    adapter, REPO, PR_NUMBER, {}, map_path, recovery_plan,
                    source_revision=SHA)

            self.assertEqual(
                (adapter.create_calls, adapter.reply_calls,
                 adapter.update_calls), (0, 0, 0))
            self.assertEqual(
                {call[3] for call in page_gh.calls},
                {REVIEW_ENDPOINT, ISSUE_ENDPOINT})
            final = {row["gitlab_note_id"]: row
                     for row in discussions.load_map(map_path)["entities"]}
            self.assertEqual(set(final), {MAPPED_NOTE, PENDING_NOTE})
            self.assertEqual(final[MAPPED_NOTE], by_note[MAPPED_NOTE])
            expected_thread = ("issue-thread-42" if pending_kind == "issue"
                               else "gh-thread-42")
            adopted = final[PENDING_NOTE]
            self.assertEqual(
                (adopted["state"], adopted["github_comment_id"],
                 adopted["github_thread_id"], adopted["mirror_id"]),
                ("active", SHARED_ID, expected_thread,
                 pending["mirror_id"]))
            self.assertNotIn(discussions.POST_INTENT_FIELD, adopted)
            self.assertEqual(adopted["content_hash"], pending["content_hash"])
            self.assertEqual(adopted["rendered_hash"],
                             discussions.content_hash(created["body"]))

    def test_mapped_review_42_adopts_pending_issue_42_without_repost(self) -> None:
        self._recover("review", "issue")

    def test_mapped_issue_42_adopts_pending_review_42_without_repost(self) -> None:
        self._recover("issue", "review")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
