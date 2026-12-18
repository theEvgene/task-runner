"""Incomplete GitLab pages must never authorize removal of mirror comments."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_mirror_mr_refresh import Workspace, map_file, refresh_round, set_mr
import lenovo_mr_discussions as reader

REQUEST = {"gitlabProject": "org/project", "mrIid": 7, "gitlabHost": "example.invalid"}


def discussion(i):
    return {"id": str(i), "notes": [{"id": i, "body": "open"}]}


class DiscussionPaginationTests(unittest.TestCase):
    def test_repeated_full_page_never_cleans_up_missing_discussion(self):
        ws = Workspace().build()
        self.addCleanup(ws.teardown)
        set_mr(ws, discussions=[discussion(101)])
        proc, *_ = refresh_round(ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        before = ws.github_state.read_bytes(), map_file(ws).read_bytes()
        # The offline endpoint serves the same array on every request.
        set_mr(ws, discussions=[discussion(i) for i in range(1, 101)])
        proc, _, _, job, *_ = refresh_round(
            ws, state_name="retry.json", receipt_name="retry-receipt.json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("discussions-unreadable", job.stdout)
        self.assertEqual(before, (ws.github_state.read_bytes(), map_file(ws).read_bytes()))

    def test_full_last_allowed_page_is_not_proof_of_completion(self):
        pages = iter([[discussion(i) for i in range(1, 101)],
                      [discussion(i) for i in range(101, 201)]])
        with patch.object(reader, "MAX_PAGES", 2):
            with self.assertRaises(reader.Stop) as caught:
                reader.read_discussions(REQUEST, lambda *_: next(pages, []))
        self.assertEqual(caught.exception.reason, "discussions-unreadable")

    def test_exact_page_with_empty_terminal_page_is_complete(self):
        pages = iter([[discussion(i) for i in range(1, 101)], []])
        self.assertEqual(len(reader.read_discussions(REQUEST, lambda *_: next(pages))), 100)

    def test_short_overlapping_final_page_is_rejected(self) -> None:
        first = [discussion(i) for i in range(1, 101)]
        pages = iter([first, [discussion(100)]])
        with self.assertRaises(reader.Stop) as caught:
            reader.read_discussions(REQUEST, lambda *_: next(pages))
        self.assertEqual(caught.exception.reason, "discussions-unreadable")
        self.assertIn("repeated", caught.exception.detail)
