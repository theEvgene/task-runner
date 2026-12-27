"""Offline selector coverage for the fleet eval suite."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests_selection import select_affected


class FleetSelection(unittest.TestCase):
    tests = ["evals/fleet/test_a.py", "evals/fleet/test_b.py"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in [*self.tests, "evals/fleet/replay.py", "evals/fleet/cases.json",
                    "evals/fleet/prompt.md", "evals/fleet/pilot/test_nested.py",
                    "evals/other/test_other.py", "scripts/replay.py", "tests/test_other.py"]:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("import replay" if rel in self.tests else "", encoding="utf-8")

    def selection(self, *changes, select_all=False):
        plan = select_affected(self.root, list(changes), select_all=select_all)
        return {s["id"]: s["test_files"] for s in plan["selected_suites"]}

    def test_inputs_including_deletions(self):
        for name in ("replay.py", "cases.json", "prompt.md", "deleted.py", "pilot/deleted.json"):
            with self.subTest(name=name):
                self.assertEqual(self.selection("evals/fleet/" + name), {"evals/fleet": self.tests})

    def test_narrow_selection(self):
        self.assertEqual(self.selection(self.tests[0]), {"evals/fleet": self.tests[:1]})
        self.assertEqual(self.selection("scripts/replay.py", "evals/other/test_other.py",
                                        "evals/fleet/pilot/test_nested.py", "evals/fleet/test_removed.py"), {})

    def test_all_only_includes_existing_immediate_tests(self):
        self.assertEqual(self.selection("evals/fleet/test_removed.py", select_all=True),
                         {"evals/fleet": self.tests, "tests/test_other.py": ["tests/test_other.py"]})
