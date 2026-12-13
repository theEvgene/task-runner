"""Static contract for discoverable Desktop shortcuts and rollout evidence."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/lenovo-worker-desktop.md"
INDEX = ROOT / "AGENTS.md"
ROLLOUT = ROOT / "docs/two-host-rollout.md"
DUAL = ROOT / "docs/two-host-dual-rollout.md"
OPERATOR = ROOT / "docs/lenovo-worker-operator.md"
SCREEN = ROOT / "docs/lenovo-queue-screen.md"
START = ROOT / "scripts/lenovo_worker/Start-Worker.bat"
STOP = ROOT / "scripts/lenovo_worker/Stop-Worker.bat"
STATUS = ROOT / "scripts/lenovo_worker/Queue-Status.bat"


class EntryTests(unittest.TestCase):
    def test_three_shortcuts_and_canonical_route(self):
        guide = GUIDE.read_text(encoding="utf-8")
        for name, script in (("1 - Start Worker.lnk", START),
                             ("2 - Stop Worker.lnk", STOP),
                             ("3 - Queue Status.lnk", STATUS)):
            self.assertIn(name, guide)
            self.assertIn(script.name, guide)
            self.assertTrue(script.is_file())
        self.assertIn("desktop_worker.py", guide)
        self.assertIn("docs/lenovo-worker-desktop.md", INDEX.read_text(encoding="utf-8"))
        for path in (ROLLOUT, DUAL, OPERATOR, SCREEN):
            self.assertIn("lenovo-worker-desktop.md", path.read_text(encoding="utf-8"))

    def test_scheduling_not_completion(self):
        guide = GUIDE.read_text(encoding="utf-8")
        for text in ("signed release", "25 seconds", "restart-receipt.json",
                     "outside a Job", "No breakaway flag", "lenovo-worker-revision/1"):
            self.assertIn(text, guide)


if __name__ == "__main__":
    unittest.main()
