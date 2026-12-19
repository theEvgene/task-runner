"""Recovery and local-preserved counts must key GitHub comment namespace."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_namespace", SCRIPTS / "github_ops.py")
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
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/{PR_NUMBER}/comments"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/{PR_NUMBER}/comments"


class PageGitHub:
    """Production ``_gh`` double with separate review and issue pages."""

    def __init__(self, review: list[dict], issue: list[dict]) -> None:
        self.payloads = {
            REVIEW_ENDPOINT: json.dumps([review]),
            ISSUE_ENDPOINT: json.dumps([issue]),
        }
        self.calls: list[tuple] = []

    def __call__(self, *args: str, **kwargs) -> str:
        del kwargs
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp") \
                and args[3] in self.payloads:
            return self.payloads[args[3]]
        raise AssertionError(f"unexpected gh call: {args!r}")


class StrictProductionAdapter:
    """Read through production parsing; forbid any recovery or cleanup write."""

    def __init__(self, comments: list[dict] | None = None) -> None:
        self.comments = comments
        self.create_calls = self.reply_calls = self.update_calls = 0

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        if self.comments is not None:
            return [dict(row) for row in self.comments]
        return github_ops.list_pr_comments(repo, pr_number)

    def create_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.create_calls += 1
        raise AssertionError("unexpected recovery repost")

    def reply_to_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.reply_calls += 1
        raise AssertionError("unexpected recovery reply")

    def update_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.update_calls += 1
        raise AssertionError("unexpected recovery update")


def review_row(comment_id: int, body: str) -> dict:
    return {
        "id": comment_id, "node_id": f"PRRC_{comment_id}", "body": body,
        "user": {"login": "mirror-fixture"}, "outdated": False,
        "path": "src/a.py", "line": 2, "side": "RIGHT",
        "commit_id": SHA,
    }


def issue_row(comment_id: int, body: str) -> dict:
    return {
        "id": comment_id, "node_id": f"IC_{comment_id}", "body": body,
        "user": {"login": "mirror-fixture"}, "outdated": False,
    }


def mapped_entity(note_id: int, body: str, *, comment_id: int,
                  thread_id: str, disc_id: str) -> dict:
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": disc_id,
        "gitlab_note_id": note_id, "github_pr_number": PR_NUMBER,
        "github_thread_id": thread_id, "github_comment_id": comment_id,
        "content_hash": discussions.content_hash(body),
        "source_revision": SHA, "last_synced_at": "2026-01-01T00:00:00+00:00",
        "state": "active", "is_root": True, "anchor": None,
        "outdated": False, "rendered_hash": None,
    }


def pending_entity(note_id: int, body: str, *, mirror_id: str,
                   disc_id: str, review: bool) -> dict:
    rendered = body + f"\n\n<!-- mirror-mr:{mirror_id} -->"
    anchor = None
    intent = {
        "op": "create",
        "rendered_hash": discussions.content_hash(rendered),
        "anchor": None, "path": None, "line": None, "side": None,
        "commit_id": None, "outdated": False, "is_root": True,
        "parent_key": None, "parent_comment_id": None,
        "parent_thread_id": None,
    }
    if review:
        anchor = {"path": "src/a.py", "line": 2, "side": "RIGHT",
                  "post_path": "src/a.py", "commit_sha": SHA}
        intent.update({"path": "src/a.py", "line": 2, "side": "RIGHT",
                       "commit_id": SHA})
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": disc_id,
        "gitlab_note_id": note_id, "github_pr_number": PR_NUMBER,
        "github_thread_id": None, "github_comment_id": None,
        "content_hash": discussions.content_hash(body),
        "source_revision": SHA, "last_synced_at": None,
        "state": "pending", "is_root": True, "anchor": anchor,
        "outdated": False, "rendered_hash": None, "mirror_id": mirror_id,
        discussions.POST_INTENT_FIELD: intent,
    }


class CommentNamespaceTests(unittest.TestCase):
    def _plan(self, entities: list[dict], raw: list) -> dict:
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw)

    def _sync_production(self, map_path: Path, entities: list[dict],
                         raw: list, review: list[dict],
                         issue: list[dict]) -> tuple[dict, dict]:
        page_gh = PageGitHub(review, issue)
        adapter = StrictProductionAdapter()
        with patch.object(github_ops, "_gh", page_gh):
            result = sync.sync_discussions(
                adapter, REPO, PR_NUMBER, {}, map_path,
                self._plan(entities, raw), source_revision=SHA)
        return result, page_gh

    def test_production_preserved_counts_issue_collision_for_review_copy(
            self) -> None:
        body = "mapped review body"
        raw = [raw_disc("d1", [raw_note(
            10, body, path="src/a.py", line=2)])]
        entities = [mapped_entity(
            10, body, comment_id=1001, thread_id="gh-thread-1001",
            disc_id="d1")]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            result, page_gh = self._sync_production(
                map_path, entities, raw,
                [review_row(1001, body)],
                [issue_row(1001, "foreign local issue comment")])
        self.assertEqual(result["localPreserved"], 1)
        self.assertEqual(result["applied"], {"noop": 1})
        self.assertEqual({call[3] for call in page_gh.calls},
                         {REVIEW_ENDPOINT, ISSUE_ENDPOINT})

    def test_production_preserved_counts_review_collision_for_issue_copy(
            self) -> None:
        body = "mapped issue body"
        raw = [raw_disc("d1", [raw_note(10, body)])]
        entities = [mapped_entity(
            10, body, comment_id=1001, thread_id="issue-thread-1001",
            disc_id="d1")]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            result, _ = self._sync_production(
                map_path, entities, raw,
                [review_row(1001, "foreign local review comment")],
                [issue_row(1001, body)])
        self.assertEqual(result["localPreserved"], 1)
        self.assertEqual(result["applied"], {"noop": 1})

    def test_production_recovery_ignores_mapped_collision_for_issue_root(
            self) -> None:
        raw = [
            raw_disc("d1", [raw_note(
                10, "mapped review root", path="src/a.py", line=2)]),
            raw_disc("d2", [raw_note(20, "pending issue root")]),
        ]
        entities = [
            mapped_entity(10, "mapped review root", comment_id=1001,
                          thread_id="gh-thread-1001", disc_id="d1"),
            pending_entity(20, "pending issue root", mirror_id="issue-mirror",
                           disc_id="d2", review=False),
        ]
        rendered = "pending issue root\n\n<!-- mirror-mr:issue-mirror -->"
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            result, _ = self._sync_production(
                map_path, entities, raw,
                [review_row(1001, "mapped review root")],
                [issue_row(1001, rendered)])
            saved = discussions.load_map(map_path)
        by_note = {row["gitlab_note_id"]: row for row in saved["entities"]}
        self.assertEqual(
            (by_note[20]["state"], by_note[20]["github_comment_id"],
             by_note[20]["github_thread_id"]),
            ("active", 1001, "issue-thread-1001"))
        self.assertNotIn(discussions.POST_INTENT_FIELD, by_note[20])
        self.assertEqual((by_note[10]["state"], by_note[10]["github_comment_id"],
                          by_note[10]["github_thread_id"]),
                         ("active", 1001, "gh-thread-1001"))
        self.assertEqual(result["localPreserved"], 0)

    def test_production_recovery_ignores_mapped_collision_for_review_root(
            self) -> None:
        raw = [
            raw_disc("d1", [raw_note(10, "mapped issue root")]),
            raw_disc("d2", [raw_note(
                20, "pending review root", path="src/a.py", line=2)]),
        ]
        entities = [
            mapped_entity(10, "mapped issue root", comment_id=1001,
                          thread_id="issue-thread-1001", disc_id="d1"),
            pending_entity(20, "pending review root", mirror_id="review-mirror",
                           disc_id="d2", review=True),
        ]
        rendered = "pending review root\n\n<!-- mirror-mr:review-mirror -->"
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            result, _ = self._sync_production(
                map_path, entities, raw,
                [review_row(1001, rendered)],
                [issue_row(1001, "mapped issue root")])
            saved = discussions.load_map(map_path)
        by_note = {row["gitlab_note_id"]: row for row in saved["entities"]}
        self.assertEqual(
            (by_note[20]["state"], by_note[20]["github_comment_id"],
             by_note[20]["github_thread_id"]),
            ("active", 1001, "gh-thread-1001"))
        self.assertNotIn(discussions.POST_INTENT_FIELD, by_note[20])
        self.assertEqual((by_note[10]["state"], by_note[10]["github_comment_id"],
                          by_note[10]["github_thread_id"]),
                         ("active", 1001, "issue-thread-1001"))
        self.assertEqual(result["localPreserved"], 0)

    def test_thread_prefix_only_rows_keep_namespaces_for_preserved_count(
            self) -> None:
        body = "mapped issue body"
        raw = [raw_disc("d1", [raw_note(10, body)])]
        entities = [mapped_entity(
            10, body, comment_id=1001, thread_id="issue-thread-1001",
            disc_id="d1")]
        rows = [
            {"id": 1001, "comment_id": 1001,
             "thread_id": "gh-thread-1001", "body": "foreign review row",
             "path": "src/a.py", "line": 2},
            {"comment_id": 1001, "thread_id": "issue-thread-1001",
             "body": body, "path": None, "line": None},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            adapter = StrictProductionAdapter(rows)
            result = sync.sync_discussions(
                adapter, REPO, PR_NUMBER, {}, map_path,
                self._plan(entities, raw), source_revision=SHA)
        self.assertEqual(result["localPreserved"], 1)
        self.assertEqual(adapter.create_calls + adapter.reply_calls
                         + adapter.update_calls, 0)

    def test_production_ambiguous_recovery_still_refuses_without_mutation(
            self) -> None:
        body = "pending issue root"
        raw = [raw_disc("d1", [raw_note(20, body)])]
        entities = [pending_entity(
            20, body, mirror_id="ambiguous-mirror", disc_id="d1",
            review=False)]
        rendered = body + "\n\n<!-- mirror-mr:ambiguous-mirror -->"
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            discussions.save_map(
                map_path, {"version": discussions.MAP_SCHEMA,
                           "entities": entities})
            adapter = StrictProductionAdapter()
            page_gh = PageGitHub(
                [], [issue_row(1001, rendered), issue_row(1002, rendered)])
            with patch.object(github_ops, "_gh", page_gh):
                with self.assertRaises(discussions.Stop) as caught:
                    sync.sync_discussions(
                        adapter, REPO, PR_NUMBER, {}, map_path,
                        self._plan(entities, raw), source_revision=SHA)
            saved = discussions.load_map(map_path)
        self.assertEqual(
            (caught.exception.reason, caught.exception.code,
             caught.exception.verdict),
            ("discussion-recovery-ambiguous", 3, "unknown"))
        self.assertEqual(adapter.create_calls + adapter.reply_calls
                         + adapter.update_calls, 0)
        self.assertEqual(saved["entities"], entities)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
