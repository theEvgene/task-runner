"""Static operator entry contract, with no runtime/Windows dependency."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
START = ROOT / "scripts/lenovo_worker/Start-Worker.bat"
STOP = ROOT / "scripts/lenovo_worker/Stop-Worker.bat"
EXAMPLE = ROOT / "scripts/lenovo_worker/config.queues.example.json"
GUIDE = ROOT / "docs/lenovo-worker-operator.md"
INDEX = ROOT / "AGENTS.md"


class EntryTests(unittest.TestCase):
    def test_wrappers_use_checkout_and_preserve_exit(self):
        for intent, path in (("start", START), ("stop", STOP)):
            with self.subTest(intent=intent):
                content = path.read_text(encoding="utf-8-sig")
                self.assertIn(r'python "%~dp0worker_operator.py" ' + intent + r' --config "%CONFIG%"', content)
                self.assertIn('if "%RC%"=="0" (', content)
                self.assertIn("timeout /t 5 /nobreak", content)
                self.assertIn(") else (\n  pause\n)", content)
                self.assertIn("endlocal & exit /b %RC%", content)
    def test_example_and_index(self):
        config = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(config["schema"], "lenovo-worker-queues/1")
        self.assertEqual(set(config["queues"]), {"primary", "secondary"})
        self.assertNotIn("workerDir", config)
        self.assertIn("docs/lenovo-worker-operator.md", INDEX.read_text(encoding="utf-8"))
        for word in ("Start-Worker.bat", "Stop-Worker.bat", "ownedUnknown"):
            self.assertIn(word, GUIDE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
