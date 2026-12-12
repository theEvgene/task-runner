"""Static launch and index contract; no queue/worker runtime dependencies."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "scripts/lenovo_worker/Show-Queue.bat"
STATUS = ROOT / "scripts/lenovo_worker/Queue-Status.bat"
GUIDE = ROOT / "docs/lenovo-queue-screen.md"
AGENTS = ROOT / "AGENTS.md"


class QueueScreenEntryTests(unittest.TestCase):
    def test_batch_uses_canonical_cli_config_and_exit(self):
        for path in (LAUNCHER, STATUS):
            with self.subTest(path=path.name):
                launcher = path.read_text(encoding="utf-8-sig")
                self.assertIn(r'set "CONFIG=%LOCALAPPDATA%\task-runner\lenovo-worker.json"', launcher)
                self.assertIn(r'if not "%~1" == "" set "CONFIG=%~1"', launcher)
                self.assertIn(r'python "%~dp0queue_screen.py" --config "%CONFIG%"', launcher)
                self.assertIn('set "RC=%ERRORLEVEL%"', launcher)
                self.assertIn("exit /b %RC%", launcher)

    def test_agent_index_and_guide_name_one_read_only_entry(self):
        guide = GUIDE.read_text(encoding="utf-8")
        self.assertIn("Show-Queue.bat", guide)
        self.assertIn("Queue-Status.bat", guide)
        self.assertIn("queue_screen.py", guide)
        self.assertIn("test_queue_screen_entry.py", guide)
        self.assertIn("read-only", guide)
        entries = [line for line in AGENTS.read_text(encoding="utf-8").splitlines()
                   if line.startswith("- ") and "docs/lenovo-queue-screen.md" in line]
        self.assertEqual(len(entries), 1)
        self.assertIn("scripts/lenovo_worker/Show-Queue.bat", entries[0])
        self.assertIn("scripts/lenovo_worker/Queue-Status.bat", entries[0])
        self.assertIn("read-only", entries[0])


if __name__ == "__main__":
    unittest.main()
