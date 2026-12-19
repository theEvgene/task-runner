"""Offline diff-scope and marker-bypass regressions for the staged guard.

Throwaway Git repositories and inert text fixtures only: no fixture command is
executed and nothing contacts Lenovo.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts" / "lenovo_guard.py"


class DiffScopeTests(unittest.TestCase):
    maxDiff = 2000

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lenovo-guard-diff-")
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "guard-test@example.com")
        self.git("config", "user.name", "guard-test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def write(self, relative: str, content: str) -> Path:
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def stage(self, relative: str, content: str) -> None:
        self.write(relative, content)
        self.git("add", "--", relative)

    def run_guard(self) -> subprocess.CompletedProcess[str]:
        self.assertTrue(GUARD.is_file(), f"missing guard CLI: {GUARD}")
        return subprocess.run(
            [sys.executable, str(GUARD)],
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def assert_clean(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(
            result.returncode,
            0,
            f"expected clean exit 0: {result.stdout}{result.stderr}",
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def assert_blocked(
        self,
        result: subprocess.CompletedProcess[str],
        relative: str,
        line: int,
        reason_fragment: str,
    ) -> None:
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, f"expected block: {output}")
        self.assertIn(f"{relative}:{line}:", output)
        self.assertIn(reason_fragment.lower(), output.lower())

    def test_unchanged_historical_violation_does_not_block_clean_staged_line(
        self,
    ) -> None:
        historical = (
            "import subprocess\n"
            'subprocess.run(["schtasks", "/create", "/tn", "Historical"])\n'
            'print("v1")\n'
        )
        self.stage("scripts/ops.py", historical)
        self.git("commit", "-qm", "historical")

        self.stage("scripts/ops.py", historical.replace('"v1"', '"v2"'))
        self.assert_clean(self.run_guard())

    def test_changed_staged_violation_blocks_while_historical_line_is_ignored(
        self,
    ) -> None:
        historical = (
            "import subprocess\n"
            'subprocess.run(["schtasks", "/create", "/tn", "Historical"])\n'
            'print("v1")\n'
        )
        self.stage("scripts/ops.py", historical)
        self.git("commit", "-qm", "historical")

        changed = (
            "import subprocess\n"
            'subprocess.run(["schtasks", "/create", "/tn", "Historical"])\n'
            'print("v2")\n'
            'subprocess.run(["reg", "add", "HKCU\\\\Software\\\\GuardTest", '
            '"/v", "X", "/d", "1"])\n'
        )
        self.stage("scripts/ops.py", changed)
        result = self.run_guard()
        self.assert_blocked(result, "scripts/ops.py", 4, "registry")
        self.assertNotIn("scripts/ops.py:2:", result.stdout + result.stderr)

    def test_content_marker_does_not_bypass_staged_violation(self) -> None:
        self.stage(
            "scripts/marked.py",
            "# t-worker-lenovo-guard/1\n"
            "import subprocess\n"
            'subprocess.run(["schtasks", "/create", "/tn", "Marked"])\n',
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/marked.py", 3, "scheduled task")

    def test_exact_guard_path_remains_self_exempt(self) -> None:
        target = self.repo / "scripts" / "lenovo_guard.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(GUARD, target)
        self.git("add", "--", "scripts/lenovo_guard.py")
        self.assert_clean(self.run_guard())


if __name__ == "__main__":
    unittest.main()
