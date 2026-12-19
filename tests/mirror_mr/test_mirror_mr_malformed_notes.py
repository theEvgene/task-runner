"""Malformed GitLab discussion reads must fail closed before any mirror write."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

if __package__:
    from .test_mirror_mr_discussions import (SHA, active_entity,
                                             discussions, sync)
else:
    from test_mirror_mr_discussions import (SHA, active_entity,
                                            discussions, sync)

import lenovo_mr_discussions as reader  # noqa: E402
from mirror_mr_common import Stop  # noqa: E402

REPO = "o/r"
PR_NUMBER = 1
MR_IID = 7
REQUEST = {
    "gitlabProject": "org/project",
    "mrIid": MR_IID,
    "gitlabHost": "example.invalid",
}


def existing_map() -> dict:
    return {
        "version": discussions.MAP_SCHEMA,
        "entities": [active_entity(
            10, "root body", comment_id=1001,
            thread_id="issue-thread-1001")],
    }


class RecordingGitHub:
    """Own one mirrored comment and record every attempted GitHub mutation."""

    def __init__(self) -> None:
        self.comments = {
            1001: {
                "id": 1001, "comment_id": 1001,
                "thread_id": "issue-thread-1001",
                "body": "root body", "path": None, "line": None,
                "outdated": False, "hidden": False, "is_review": False,
                "author": "mirror-fixture",
            },
        }
        self.writes: list[tuple[str, int]] = []
        self._next_id = 2000

    def list_pr_comments(self, repo: str, pr_number: int) -> list[dict]:
        del repo, pr_number
        return [dict(self.comments[key]) for key in sorted(self.comments)]

    def delete_discussion_comment(self, repo: str, pr_number: int,
                                  comment_id: int, *,
                                  thread_id: str | None = None) -> None:
        del repo, pr_number, thread_id
        self.writes.append(("delete", int(comment_id)))
        self.comments.pop(int(comment_id), None)

    def hide_discussion_comment(self, repo: str, pr_number: int,
                                comment_id: int, hidden: bool = True, *,
                                thread_id: str | None = None) -> dict:
        del repo, pr_number, thread_id
        self.writes.append(("hide", int(comment_id)))
        row = self.comments[int(comment_id)]
        row["hidden"] = bool(hidden)
        return dict(row)

    def update_discussion_comment(self, repo: str, pr_number: int,
                                  comment_id: int, body: str, *,
                                  path=None, line=None, commit_id=None,
                                  outdated=False,
                                  thread_id: str | None = None) -> dict:
        del repo, pr_number, path, line, commit_id, thread_id
        self.writes.append(("update", int(comment_id)))
        row = self.comments[int(comment_id)]
        row.update(body=body, outdated=bool(outdated))
        return dict(row)

    def create_discussion_comment(self, repo: str, pr_number: int, body: str,
                                  *, path=None, line=None, commit_id=None,
                                  outdated=False, side: str = "RIGHT") -> dict:
        del repo, pr_number, path, line, commit_id, outdated, side
        self._next_id += 1
        self.writes.append(("create", self._next_id))
        row = {
            "id": self._next_id, "comment_id": self._next_id,
            "thread_id": f"issue-thread-{self._next_id}",
            "body": body, "path": None, "line": None,
            "outdated": False, "hidden": False, "is_review": False,
            "author": "mirror-fixture",
        }
        self.comments[self._next_id] = row
        return dict(row)

    def reply_to_discussion_comment(self, repo: str, pr_number: int,
                                    thread_id: str, parent_comment_id: int,
                                    body: str) -> dict:
        del repo, pr_number, thread_id
        self._next_id += 1
        self.writes.append(("reply", self._next_id))
        row = {
            "id": self._next_id, "comment_id": self._next_id,
            "thread_id": f"issue-thread-{self._next_id}",
            "body": body, "path": None, "line": None,
            "outdated": False, "hidden": False, "is_review": False,
            "in_reply_to_id": int(parent_comment_id),
            "author": "mirror-fixture",
        }
        self.comments[self._next_id] = row
        return dict(row)


def read_plan_sync(raw: list, mode: str, github: RecordingGitHub,
                   map_path: Path) -> dict:
    """Run read_discussions -> planner -> sync for one existing mapping."""

    map_data = discussions.load_map(map_path)
    normalised = reader.read_discussions(
        REQUEST, lambda _host, _endpoint: raw)
    plan = discussions.plan_discussion_sync(
        map_data, mr_iid=MR_IID, pr_number=PR_NUMBER,
        source_revision=SHA, discussions=normalised, mode=mode)
    return sync.sync_discussions(
        github, REPO, PR_NUMBER, map_data, map_path, plan,
        source_revision=SHA)


class MalformedNotesTests(unittest.TestCase):
    def assert_fails_closed(self, raw: list) -> None:
        for mode in discussions.MODES:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    map_path = Path(tmp) / "map.json"
                    discussions.save_map(map_path, existing_map())
                    before = map_path.read_bytes()
                    github = RecordingGitHub()
                    with self.assertRaises(Stop) as caught:
                        read_plan_sync(raw, mode, github, map_path)
                    self.assertEqual(caught.exception.reason,
                                     "discussions-unreadable")
                    self.assertEqual(github.writes, [])
                    self.assertEqual(map_path.read_bytes(), before)

    def test_null_notes_fail_closed_in_both_modes(self) -> None:
        self.assert_fails_closed([{"id": "d1", "notes": None}])

    def test_malformed_discussion_fails_closed_in_both_modes(self) -> None:
        for raw in ([None], ["not-a-discussion"]):
            with self.subTest(raw=raw):
                self.assert_fails_closed(raw)

    def test_missing_note_id_fails_closed_in_both_modes(self) -> None:
        payloads = (
            [{"id": "d1", "notes": [{"body": "root body"}]}],
            [{"id": "d1", "notes": [{"id": None, "body": "root body"}]}],
        )
        for raw in payloads:
            with self.subTest(raw=raw):
                self.assert_fails_closed(raw)


class ValidDiscussionReadTests(unittest.TestCase):
    def test_valid_empty_response_still_applies_cleanup_in_both_modes(self) -> None:
        expected = {
            "open-only": ("delete", "deleted"),
            "review": ("hide", "hidden"),
        }
        for mode, (op, target) in expected.items():
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    map_path = Path(tmp) / "map.json"
                    discussions.save_map(map_path, existing_map())
                    github = RecordingGitHub()
                    result = read_plan_sync([], mode, github, map_path)
                    final = discussions.load_map(map_path)["entities"][0]
                self.assertEqual(github.writes, [(op, 1001)])
                self.assertEqual(final["state"], target)
                self.assertEqual(result["counts"][op], 1)

    def test_system_notes_are_filtered_without_github_writes(self) -> None:
        raw = [
            {
                "id": "system-only",
                "notes": [{
                    "id": 90, "body": "changed title", "system": True,
                }],
            },
            {
                "id": "d1",
                "notes": [
                    {"id": 91, "body": "assigned", "system": True},
                    {"id": 10, "body": "root body"},
                ],
            },
        ]
        for mode in discussions.MODES:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    map_path = Path(tmp) / "map.json"
                    discussions.save_map(map_path, existing_map())
                    before = map_path.read_bytes()
                    github = RecordingGitHub()
                    result = read_plan_sync(raw, mode, github, map_path)
                    self.assertEqual(github.writes, [])
                    self.assertEqual(result["counts"]["noop"], 1)
                    self.assertEqual(
                        (result["openDiscussions"], result["openNotes"]),
                        (1, 1))
                    self.assertEqual(map_path.read_bytes(), before)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
