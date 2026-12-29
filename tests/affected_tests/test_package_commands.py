import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class PackageCommands(unittest.TestCase):
    def test_commands(self):
        scripts = json.loads((ROOT / "package.json").read_text())["scripts"]
        for key in ("test", "test:affected"):
            self.assertEqual(scripts[key], "node scripts/affected-tests.mjs")
        self.assertEqual(scripts["test:full"], "node scripts/coverage.mjs --full")
        self.assertEqual(scripts["test:coverage"], "node scripts/coverage.mjs --coverage")

    def test_full_fixture_preserves_failure_and_runs_both_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for area in ("plain", "package", "fleet"):
                directory = root / ("evals" if area == "fleet" else "tests") / area
                directory.mkdir(parents=True)
                if area == "package":
                    (directory / "__init__.py").touch()
                (directory / "test_sample.py").write_text(
                    f"print('ran-{area}')\n" +
                    ("raise RuntimeError('fixture failure')" if area == "plain" else "")
                )
            (root / "sample.test.mjs").write_text("console.log('ran-node')")
            result = subprocess.run(
                [shutil.which("node") or "node", ROOT / "scripts/coverage.mjs", "--full"],
                cwd=root, env={**os.environ, "PYTHON": sys.executable},
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fixture failure", result.stderr)
            for marker in ("ran-plain", "ran-package", "ran-fleet", "ran-node"):
                self.assertEqual(result.stdout.count(marker), 1, result.stdout)
