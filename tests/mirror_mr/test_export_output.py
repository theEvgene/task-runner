"""Boundary tests for bounded ASCII-safe JSON stdout helpers."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"))

from export_output import emit_refused, emit_result  # noqa: E402


class ExportOutputBoundaryTest(unittest.TestCase):
    def test_refused_and_oversized_success_never_truncate_json(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            emit_refused(
                "mr-export/1",
                "bad-input",
                "Кириллица " * 40,
                max_bytes=120,
            )
        raw_refused = stdout.getvalue().strip()
        self.assertLessEqual(len(raw_refused.encode("ascii")), 120)
        parsed_refused = json.loads(raw_refused)
        self.assertEqual(parsed_refused["outcome"], "refused")
        self.assertEqual(parsed_refused["reason"], "bad-input")

        cleaned = []
        stdout2 = io.StringIO()
        stderr2 = io.StringIO()
        with contextlib.redirect_stdout(stdout2), contextlib.redirect_stderr(stderr2):
            rc = emit_result(
                {"schema": "mr-export/1", "outcome": "ok", "title": "Заголовок " * 30},
                schema="mr-export/1",
                max_bytes=140,
                on_overflow=lambda: cleaned.append(True),
            )
        self.assertEqual(rc, 1)
        self.assertEqual(cleaned, [True])
        raw_overflow = stdout2.getvalue().strip()
        self.assertLessEqual(len(raw_overflow.encode("ascii")), 140)
        parsed_overflow = json.loads(raw_overflow)
        self.assertEqual(parsed_overflow["outcome"], "refused")
        self.assertEqual(parsed_overflow["reason"], "stdout-limit-exceeded")


if __name__ == "__main__":
    unittest.main()
