"""Recovery must fail closed on malformed production comment pages."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_invalid_pages", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

if __package__:
    from .test_mirror_mr_discussion_recovery import LostResponseGitHub
    from .test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                             raw_note, sync)
else:
    from test_mirror_mr_discussion_recovery import LostResponseGitHub
    from test_mirror_mr_discussions import (SHA, discussions, raw_disc,
                                            raw_note, sync)

REPO = "o/r"
PR_NUMBER = 1
REVIEW_ENDPOINT = f"repos/{REPO}/pulls/{PR_NUMBER}/comments"
ISSUE_ENDPOINT = f"repos/{REPO}/issues/{PR_NUMBER}/comments"
EMPTY_PAGES = json.dumps([[]])


class PageGitHub:
    """Production ``_gh`` double returning chosen endpoint pages."""

    def __init__(self, review_payload: str, issue_payload: str) -> None:
        self.payloads = {
            REVIEW_ENDPOINT: review_payload,
            ISSUE_ENDPOINT: issue_payload,
        }
        self.calls: list[tuple] = []

    def __call__(self, *args: str, **kwargs) -> str:
        del kwargs
        self.calls.append(args)
        if args[:3] == ("api", "--paginate", "--slurp") \
                and args[3] in self.payloads:
            return self.payloads[args[3]]
        raise AssertionError(f"unexpected gh call: {args!r}")


class ProductionRecoveryAdapter:
    """Run production comment reads while forbidding any recovery repost."""

    def __init__(self) -> None:
        self.create_calls = self.reply_calls = self.update_calls = 0

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        return github_ops.list_pr_comments(repo, pr_number)

    def create_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.create_calls += 1
        raise AssertionError("recovery unexpectedly attempted a repost")

    def reply_to_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.reply_calls += 1
        raise AssertionError("recovery unexpectedly attempted a reply")

    def update_discussion_comment(self, *args, **kwargs) -> dict:
        del args, kwargs
        self.update_calls += 1
        raise AssertionError("recovery unexpectedly attempted an update")


@contextmanager
def pending_case(kind: str):
    """Create a real pending root intent after a lost GitHub POST response."""

    note_kwargs = {"path": "src/a.py", "line": 2} if kind == "review" else {}
    raw = [raw_disc("d1", [raw_note(10, "root body", **note_kwargs)])]
    with tempfile.TemporaryDirectory() as tmp:
        map_path = Path(tmp) / "map.json"
        lost = LostResponseGitHub(map_path, lose_root=True)
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA,
            discussions=raw)
        try:
            sync.sync_discussions(
                lost, REPO, PR_NUMBER, {}, map_path, plan,
                source_revision=SHA)
        except Exception as error:
            if getattr(error, "reason", None) != "discussion-sync-partial":
                raise
        else:
            raise AssertionError("lost POST did not leave a pending intent")
        saved = discussions.load_map(map_path)
        if len(saved["entities"]) != 1 \
                or len(lost.comments) != 1:
            raise AssertionError("lost POST fixture did not persist one copy")
        yield raw, map_path, saved, lost


def recovery_plan(raw: list, saved: dict) -> dict:
    return discussions.plan_discussion_sync(
        {"version": discussions.MAP_SCHEMA, "entities": saved["entities"]},
        mr_iid=7, pr_number=PR_NUMBER, source_revision=SHA, discussions=raw)


def github_row(kind: str, comment: dict) -> dict:
    row = {
        "id": comment["id"],
        "node_id": "PRRC_1001",
        "body": comment["body"],
        "user": {"login": "mirror-fixture"},
        "outdated": False,
    }
    if kind == "review":
        row.update({
            "path": "src/a.py",
            "line": 2,
            "side": "RIGHT",
            "commit_id": SHA,
        })
    return row


def endpoint_pages(kind: str, comment: dict, *,
                   malformed_endpoint: str | None = None,
                   malformed_payload: str | None = None) -> tuple[str, str]:
    matching = json.dumps([[github_row(kind, comment)]])
    review = matching if kind == "review" else EMPTY_PAGES
    issue = matching if kind == "issue" else EMPTY_PAGES
    if malformed_endpoint == "pulls":
        review = malformed_payload
    elif malformed_endpoint == "issues":
        issue = malformed_payload
    return review, issue


class InvalidPageRecoveryTests(unittest.TestCase):
    def _assert_fails_closed(self, endpoint: str, payload: str) -> None:
        for kind in ("review", "issue"):
            with self.subTest(kind=kind, endpoint=endpoint):
                with pending_case(kind) as case:
                    raw, map_path, saved, lost = case
                    before_entity = saved["entities"][0]
                    comments_before = [dict(row) for row in lost.comments]
                    review, issue = endpoint_pages(
                        kind, lost.comments[0],
                        malformed_endpoint=endpoint,
                        malformed_payload=payload)
                    page_gh = PageGitHub(review, issue)
                    adapter = ProductionRecoveryAdapter()
                    with patch.object(github_ops, "_gh", page_gh):
                        with self.assertRaises(discussions.Stop) as caught:
                            sync.sync_discussions(
                                adapter, REPO, PR_NUMBER, {}, map_path,
                                recovery_plan(raw, saved),
                                source_revision=SHA)
                    self.assertEqual(
                        (caught.exception.reason, caught.exception.code,
                         caught.exception.verdict),
                        ("discussion-recovery-read-failed", 3, "unknown"))
                    self.assertEqual(
                        (adapter.create_calls, adapter.reply_calls,
                         adapter.update_calls), (0, 0, 0))
                    self.assertTrue(page_gh.calls)
                    after = discussions.load_map(map_path)
                    self.assertEqual(after["entities"], [before_entity])
                    self.assertEqual(
                        (after["entities"][0]["state"],
                         after["entities"][0]["github_comment_id"],
                         after["entities"][0]["mirror_id"],
                         after["entities"][0]["post_intent"]),
                        ("pending", None, before_entity["mirror_id"],
                         before_entity["post_intent"]))
                    self.assertEqual(lost.comments, comments_before)

    def test_empty_output_on_both_endpoints_fails_closed(self) -> None:
        for endpoint in ("pulls", "issues"):
            self._assert_fails_closed(endpoint, "")

    def test_zero_page_array_on_both_endpoints_fails_closed(self) -> None:
        for endpoint in ("pulls", "issues"):
            self._assert_fails_closed(endpoint, "[]")

    def test_object_root_on_both_endpoints_fails_closed(self) -> None:
        for endpoint in ("pulls", "issues"):
            self._assert_fails_closed(endpoint, "{}")

    def test_null_record_on_both_endpoints_fails_closed(self) -> None:
        for endpoint in ("pulls", "issues"):
            self._assert_fails_closed(endpoint, "[null]")

    def test_invalid_records_on_both_endpoints_fail_closed(self) -> None:
        payloads = (
            json.dumps([{"body": "root body"}]),
            json.dumps([{"id": None, "body": "root body"}]),
            json.dumps([{"id": "not-an-int", "body": "root body"}]),
            json.dumps(["not-a-record"]),
        )
        for endpoint in ("pulls", "issues"):
            for payload in payloads:
                self._assert_fails_closed(endpoint, payload)

    def test_valid_pages_recover_original_comment_without_repost(self) -> None:
        expected = {
            "review": "gh-thread-1001",
            "issue": "issue-thread-1001",
        }
        for kind, thread_id in expected.items():
            with self.subTest(kind=kind):
                with pending_case(kind) as case:
                    raw, map_path, saved, lost = case
                    before_entity = saved["entities"][0]
                    comments_before = [dict(row) for row in lost.comments]
                    review, issue = endpoint_pages(kind, lost.comments[0])
                    page_gh = PageGitHub(review, issue)
                    adapter = ProductionRecoveryAdapter()
                    with patch.object(github_ops, "_gh", page_gh):
                        sync.sync_discussions(
                            adapter, REPO, PR_NUMBER, {}, map_path,
                            recovery_plan(raw, saved), source_revision=SHA)
                    self.assertEqual(
                        (adapter.create_calls, adapter.reply_calls,
                         adapter.update_calls), (0, 0, 0))
                    self.assertEqual(
                        {call[3] for call in page_gh.calls},
                        {REVIEW_ENDPOINT, ISSUE_ENDPOINT})
                    final = discussions.load_map(map_path)["entities"][0]
                    self.assertEqual(
                        (final["state"], final["github_comment_id"],
                         final["github_thread_id"], final["mirror_id"]),
                        ("active", 1001, thread_id,
                         before_entity["mirror_id"]))
                    self.assertNotIn(discussions.POST_INTENT_FIELD, final)
                    self.assertEqual(final["content_hash"],
                                     before_entity["content_hash"])
                    self.assertEqual(lost.comments, comments_before)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
