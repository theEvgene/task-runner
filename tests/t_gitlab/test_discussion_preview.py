"""Compact JSON byte boundaries for discussion previews."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import core_read
from t_gitlab.chunks import _json_size


class DiscussionPreviewTests(unittest.TestCase):
    def test_clipped_last_note_and_following_thread(self):
        first = {"body": "first"}
        prefix = '"\\\n\x01\u00e9\U0001f600'
        last = {"body": prefix + "x" * 200}
        thread = {"notes": [first, last], "note_count": 2, "latest_note": last}
        following = {"notes": [{"body": "end"}], "note_count": 1}
        shell = {**thread, "latest_note": {"body": "", "body_truncated": True}}
        for length in range(len(prefix) + 1):
            clipped = {"body": prefix[:length] + "... [truncated]", "body_truncated": True}
            expected = [{**shell, "notes": [first, clipped]}]
            budget = _json_size(expected)
            self.assertEqual(core_read._bound_discussion_preview([thread, following], budget),
                             (expected, 1, True))
        full = [thread, following]
        self.assertEqual(core_read._bound_discussion_preview(full, _json_size(full)), (full, 0, False))
        self.assertEqual(core_read._bound_discussion_preview(full, _json_size(full) - 1),
                         ([thread], 1, True))

    def test_no_space_for_shell_or_truncation_marker(self):
        large = {"body": "x" * 400}
        tail = {"notes": [{"body": "tail"}], "note_count": 1}
        source = [{"notes": [large], "note_count": 1}, tail]
        self.assertEqual(core_read._bound_discussion_preview(source, 2), ([], 2, True))

        marker = {"body": "... [truncated]", "body_truncated": True}
        expected = [{"notes": [marker], "note_count": 1}]
        budget = _json_size(expected)
        self.assertEqual(core_read._bound_discussion_preview(source, budget - 1), ([], 2, True))
        self.assertEqual(core_read._bound_discussion_preview(source, budget), (expected, 1, True))

    def test_linear_serialized_bytes(self):
        notes = [{"id": i, "body": "hello"} for i in range(300)]
        data = [{"notes": notes, "latest_note": notes[-1], "note_count": len(notes)}]
        budget = _json_size(data)
        measured = []

        def measure(value):
            measured.append(_json_size(value))
            return measured[-1]

        with patch.object(core_read, "_json_size", side_effect=measure):
            self.assertEqual(core_read._bound_discussion_preview(data, budget), (data, 0, False))
        self.assertLessEqual(sum(measured), 2 * budget)
