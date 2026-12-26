"""Focused mocked unit tests for github_ops UTF-8 stdin and body readback."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

MIRROR_MR_DIR = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
if str(MIRROR_MR_DIR) not in sys.path:
    sys.path.insert(0, str(MIRROR_MR_DIR))

import github_ops  # noqa: E402


class GithubStdinTests(unittest.TestCase):
    def test_read_pr_requests_body_field(self) -> None:
        pr_url = "https://github.com/org/repo/pull/42"
        payload = {
            "url": pr_url,
            "number": 42,
            "state": "OPEN",
            "title": "feat: заголовок",
            "body": "Описание\n\nстрока 2",
            "isDraft": False,
            "headRefName": "feat/test",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
        }
        with mock.patch.object(
            github_ops, "_gh", return_value=json.dumps(payload, ensure_ascii=False)
        ) as gh_mock:
            record = github_ops.read_pr(pr_url)

        self.assertEqual(record["body"], "Описание\n\nстрока 2")
        args = gh_mock.call_args[0]
        self.assertIn("--json", args)
        fields = args[args.index("--json") + 1].split(",")
        self.assertIn("body", fields)

    def test_create_pr_passes_body_via_utf8_stdin(self) -> None:
        pr_url = "https://github.com/org/repo/pull/7"
        title = "feat(LEL-4421): поддержка кириллицы"
        body = "Первая строка\n\n- пункт 1\n- пункт 2\n"
        readback = {
            "url": pr_url,
            "number": 7,
            "state": "OPEN",
            "title": title,
            "body": body,
            "isDraft": False,
            "headRefName": "feat/cyrillic",
            "headRefOid": "1" * 40,
            "baseRefName": "main",
            "baseRefOid": "2" * 40,
        }
        calls: list[tuple[tuple[str, ...], str | None]] = []

        def fake_gh(*args: str, input_text: str | None = None) -> str:
            calls.append((args, input_text))
            if args[:2] == ("pr", "create"):
                return pr_url
            if args[:2] == ("pr", "view"):
                return json.dumps(readback, ensure_ascii=False)
            raise AssertionError(f"unexpected gh call: {args}")

        with mock.patch.object(github_ops, "_gh", side_effect=fake_gh):
            record = github_ops.create_pr(
                "org/repo", title, body, "main", "feat/cyrillic"
            )

        self.assertEqual(record["url"], pr_url)
        self.assertEqual(record["body"], body)
        create_args, create_stdin = calls[0]
        self.assertEqual(create_args[:2], ("pr", "create"))
        self.assertIn("--body-file", create_args)
        self.assertEqual(create_args[create_args.index("--body-file") + 1], "-")
        self.assertEqual(create_stdin, body)

    def test_update_pr_passes_body_via_utf8_stdin(self) -> None:
        pr_url = "https://github.com/org/repo/pull/9"
        old_title = "old title"
        new_title = "new title: кириллица"
        old_body = "old body"
        new_body = "новое описание\n\nSource: feat/x@1234567890"
        current = {
            "url": pr_url,
            "number": 9,
            "state": "OPEN",
            "title": old_title,
            "body": old_body,
            "isDraft": False,
            "headRefName": "feat/x",
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "baseRefOid": "b" * 40,
        }
        updated = {**current, "title": new_title, "body": new_body}
        view_responses = iter([
            json.dumps(current, ensure_ascii=False),
            json.dumps(updated, ensure_ascii=False),
        ])
        calls: list[tuple[tuple[str, ...], str | None]] = []

        def fake_gh(*args: str, input_text: str | None = None) -> str:
            calls.append((args, input_text))
            if args[:2] == ("pr", "view"):
                return next(view_responses)
            if args[:2] == ("pr", "edit"):
                return ""
            raise AssertionError(f"unexpected gh call: {args}")

        with mock.patch.object(github_ops, "_gh", side_effect=fake_gh):
            record = github_ops.update_pr(
                "org/repo", pr_url, title=new_title, body=new_body
            )

        self.assertEqual(record["title"], new_title)
        self.assertEqual(record["body"], new_body)
        body_edits = [
            (args, stdin)
            for args, stdin in calls
            if args[:2] == ("pr", "edit") and "--body-file" in args
        ]
        self.assertEqual(len(body_edits), 1)
        edit_args, edit_stdin = body_edits[0]
        self.assertEqual(edit_args[edit_args.index("--body-file") + 1], "-")
        self.assertEqual(edit_stdin, new_body)


if __name__ == "__main__":
    unittest.main()
