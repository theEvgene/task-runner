"""Regression tests for replaced target PRs, resolution inference, and UTF-8 PR creation."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

import github_ops  # noqa: E402
import mirror_mr_discussions as discussions  # noqa: E402
from mirror_mr_common import Stop  # noqa: E402

SHA = "a" * 40


def entity(note_id: int, body: str, *, pr_number: int = 1) -> dict:
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": "d1",
        "gitlab_note_id": note_id, "github_pr_number": pr_number,
        "github_thread_id": f"issue-thread-{2000 + note_id}",
        "github_comment_id": 2000 + note_id,
        "content_hash": discussions.content_hash(body),
        "source_revision": SHA, "last_synced_at": "2026-01-01T00:00:00+00:00",
        "state": "active", "is_root": True, "anchor": None,
        "outdated": False, "rendered_hash": None,
    }


class ForeignTargetPrTests(unittest.TestCase):
    def test_replaced_pr_mapping_rejected_before_apply_in_both_modes(self) -> None:
        saved = entity(10, "same body", pr_number=1)
        raw = [{"id": "d1", "notes": [{"id": 10, "body": "same body"}]}]
        for mode in ("open-only", "review"):
            with self.subTest(mode=mode):
                with self.assertRaises(Stop) as caught:
                    discussions.plan_discussion_sync(
                        {"version": discussions.MAP_SCHEMA,
                         "entities": [saved]},
                        mr_iid=7, pr_number=2, source_revision=SHA,
                        discussions=raw, mode=mode)
                self.assertEqual(caught.exception.reason,
                                 "discussion-map-pr-mismatch")
                self.assertIn("PR #1", caught.exception.detail)
                self.assertIn("PR #2", caught.exception.detail)


class ResolutionAndOpenCountTests(unittest.TestCase):
    def test_resolvable_resolved_note_closes_thread_in_both_modes(self) -> None:
        saved = entity(10, "body")
        raw = [{"id": "d1", "notes": [
            {"id": 10, "body": "body", "resolvable": True, "resolved": True}]}]
        expected = {"open-only": ("delete", "deleted"),
                    "review": ("hide", "hidden")}
        for mode, (op, target) in expected.items():
            with self.subTest(mode=mode):
                plan = discussions.plan_discussion_sync(
                    {"version": discussions.MAP_SCHEMA,
                     "entities": [saved]},
                    mr_iid=7, pr_number=1, source_revision=SHA,
                    discussions=raw, mode=mode)
                action = plan["actions"][0]
                self.assertEqual((action["op"], action["target_state"]),
                                 (op, target))
                self.assertEqual(
                    (plan["open_discussions"], plan["open_notes"]), (0, 0))

    def test_open_counts_exclude_resolved_threads_and_closed_notes(self) -> None:
        raw = [
            {"id": "closed", "notes": [
                {"id": 11, "body": "closed",
                 "resolvable": True, "resolved": True}]},
            {"id": "open", "notes": [
                {"id": 21, "body": "open root",
                 "resolvable": True, "resolved": False},
                {"id": 22, "body": "resolved note",
                 "resolvable": True, "resolved": True}]},
        ]
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA, discussions=raw)
        self.assertEqual(plan["open_discussions"], 1)
        self.assertEqual(plan["open_notes"], 1)
        self.assertEqual([action["key"][2] for action in plan["actions"]], [21])


class CreatePrBodyFileTests(unittest.TestCase):
    def test_create_pr_uses_utf8_body_file_stdin_and_no_inline_data(self) -> None:
        title = "Заголовок «PR»"
        body = "Описание:\r\n- строка\n> цитата\r\n"
        seen: list[tuple[list[str], dict]] = []

        def fake_run(cmd, **kwargs):
            seen.append((list(cmd), dict(kwargs)))
            if cmd[1:3] == ["pr", "create"]:
                out_text = "https://github.invalid/o/r/pull/9\n"
            elif cmd[1:3] == ["pr", "view"]:
                out_text = json.dumps({
                    "url": "https://github.invalid/o/r/pull/9",
                    "number": 9,
                })
            else:
                raise AssertionError(f"unexpected gh cmd: {cmd!r}")
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 0, out_text, "")
            return subprocess.CompletedProcess(
                cmd, 0, out_text.encode("utf-8"), b"")

        with patch.object(github_ops.subprocess, "run", side_effect=fake_run):
            record = github_ops.create_pr(
                "o/r", title, body, "main", "feature", draft=True)

        create_cmd, create_kwargs = seen[0]
        self.assertNotIn("--body", create_cmd)
        self.assertNotIn(body, create_cmd)
        self.assertEqual(create_cmd.count("--body-file"), 1)
        self.assertEqual(create_cmd[create_cmd.index("--body-file") + 1], "-")
        self.assertEqual(create_cmd[create_cmd.index("--title") + 1], title)
        self.assertEqual(create_cmd[create_cmd.index("--base") + 1], "main")
        self.assertEqual(create_cmd[create_cmd.index("--head") + 1], "feature")
        self.assertIn("--draft", create_cmd)
        raw_input = create_kwargs.get("input")
        self.assertIsNotNone(raw_input)
        stdin_bytes = (raw_input.encode("utf-8")
                       if isinstance(raw_input, str) else raw_input)
        self.assertEqual(stdin_bytes, body.encode("utf-8"))
        self.assertEqual(record["url"], "https://github.invalid/o/r/pull/9")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
