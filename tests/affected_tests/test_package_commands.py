import json
import os
from pathlib import Path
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

    def run_fixture(self, root):
        return subprocess.run(
            ["node", ROOT / "scripts/coverage.mjs", "--full"],
            cwd=root, env={**os.environ, "PYTHON": sys.executable},
            capture_output=True, text=True, timeout=30,
        )

    def test_full_fixture_preserves_failure_and_runs_both_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for area in ("plain", "package", "fleet"):
                directory = root / ("evals" if area == "fleet" else "tests") / area
                directory.mkdir(parents=True)
                if area == "package":
                    (directory / "__init__.py").touch()
                (directory / "test_sample.py").write_text(
                    f"""import unittest

def record(kind):
    with open('markers', 'a') as stream:
        print('{area}', kind, file=stream)

def test_function(tmp_path):
    record('function')
    assert '{area}' != 'plain', 'fixture failure'

class Mixed(unittest.TestCase):
    def test_method(self):
        record('method')
"""
                )
            (root / "sample.test.mjs").write_text("console.log('ran-node')")
            result = self.run_fixture(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fixture failure", result.stdout, result.stderr)
            self.assertEqual(result.stdout.count("ran-node"), 1)
            self.assertCountEqual(
                (root / "markers").read_text().splitlines(),
                [f"{area} {kind}" for area in ("plain", "package", "fleet")
                 for kind in ("function", "method")],
            )

    def test_missing_pytest_fails_even_when_node_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "evals" / "fleet").mkdir(parents=True)
            (root / "pytest.py").write_text("raise ImportError('pytest missing')")
            (root / "sample.test.mjs").write_text("console.log('ran-node')")
            result = self.run_fixture(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("pytest missing", result.stderr)
            self.assertIn("ran-node", result.stdout)
