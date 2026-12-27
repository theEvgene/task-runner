"""Exercise both CLI output paths with strict Windows stdout encoding."""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import affected_tests


class StdoutEncodingTests(unittest.TestCase):
    def invoke(self, *args):
        with io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as stdout:
            with redirect_stdout(stdout):
                status = affected_tests.main([*args, "--files"])
            stdout.seek(0)
            return status, json.load(stdout)

    def test_dry_run(self):
        plan = {"changed": ["scripts/\u0416.py"], "selected_suites": []}
        with patch.object(affected_tests, "select_affected", return_value=plan):
            self.assertEqual(self.invoke("--dry-run", "--json"), (0, plan))

    def test_summary(self):
        plan = {"selected_suites": [{"id": "unit"}]}
        for passed, status in [(True, 0), (False, 1)]:
            result = {"passed": passed, "stdout": "\u2713 \U0001f600"}
            with self.subTest(passed=passed), patch.object(
                affected_tests, "select_affected", return_value=plan
            ), patch.object(affected_tests, "_run_suite", return_value=result):
                expected = {**plan, "ok": passed, "results": [result]}
                self.assertEqual(self.invoke(), (status, expected))
