"""Offline hook integration tests for the staged Lenovo-operations guard.

Each test builds a throwaway Git repository, copies the real
``.husky/pre-commit`` hook and ``scripts/lenovo_guard.py`` into it, stubs
``npx`` and ``node`` on ``PATH`` so lint-staged/Prettier never run, and
executes the real hook through ``git hook run pre-commit``. No prohibited
Lenovo command is ever executed and no network or Lenovo host is reached.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".husky" / "pre-commit"
GUARD = ROOT / "scripts" / "lenovo_guard.py"


class HookIntegrationTests(unittest.TestCase):
    maxDiff = 2000

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lenovo-guard-hook-")
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.repo = tmp / "repo"
        self.repo.mkdir()

        self.git("init", "-q")
        self.git("config", "user.email", "guard-test@example.com")
        self.git("config", "user.name", "guard-test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

        # Copy the wiring under test and reproduce Husky's sh wrapper in the
        # temporary repo so a clean checkout (no node_modules/.husky/_)
        # exercises the same hook path.
        self.copy_file(HOOK, self.repo / ".husky" / "pre-commit")
        self.copy_file(GUARD, self.repo / "scripts" / "lenovo_guard.py")
        # Isolate Lenovo policy from the independent selection gate. This
        # fixture deliberately stages inert test-shaped payloads.
        self.write_file("scripts/" + "check_test_selection.py", "pass")
        wrapper = self.repo / ".husky" / "_" / "pre-commit"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_bytes(
            b'#!/usr/bin/env sh\nexec sh -e "$(dirname "$0")/../pre-commit" "$@"\n'
        )
        self.git("config", "core.hooksPath", ".husky/_")

        # Offline no-op shims: the hook runs lint-staged and the file-token
        # checker after the guard; this task covers only the guard wiring.
        self.bin_dir = tmp / "bin"
        self.bin_dir.mkdir()
        for name in ("npx", "node"):
            (self.bin_dir / name).write_bytes(b"#!/bin/sh\nexit 0\n")

    def copy_file(self, source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"git {' '.join(args)} failed: {result.stdout}{result.stderr}",
        )
        return result

    def write_file(self, relative: str, content: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def stage(self, relative: str, content: str) -> None:
        self.write_file(relative, content)
        self.git("add", "--", relative)

    def run_hook(self) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        path_key = next(
            (key for key in env if key.lower() == "path"), "PATH"
        )
        env[path_key] = str(self.bin_dir) + os.pathsep + env.get(path_key, "")
        env["HUSKY"] = "1"
        return subprocess.run(
            ["git", "hook", "run", "pre-commit"],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def assert_blocked(
        self, result: subprocess.CompletedProcess[str], relative: str,
        line: int, reason_fragment: str,
    ) -> None:
        output = result.stdout + result.stderr
        self.assertNotEqual(
            result.returncode, 0,
            f"expected hook block, got {result.returncode}: {output}",
        )
        self.assertIn(f"{relative}:{line}:", output)
        self.assertIn(reason_fragment.lower(), output.lower())

    def assert_silent_pass(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(
            result.returncode, 0,
            f"expected clean hook pass: {result.stdout}{result.stderr}",
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_hook_requires_zero_argument_guard_invocation(self) -> None:
        hook_text = HOOK.read_text(encoding="utf-8")
        self.assertIn("python scripts/lenovo_guard.py", hook_text)
        self.assertIsNone(
            re.search(r"lenovo_guard\.py[ \t]+[-A-Za-z0-9_/]", hook_text),
            "guard CLI contract is zero-argument",
        )

    def test_hook_blocks_staged_powershell_persistence_with_location(self) -> None:
        self.stage(
            "scripts/deploy.ps1",
            "# diagnostic helper\n"
            'Write-Output "starting"\n'
            'Register-ScheduledTask -TaskName "guard-test" -Action $action\n',
        )
        result = self.run_hook()
        self.assert_blocked(result, "scripts/deploy.ps1", 3, "scheduled task")

    def test_hook_blocks_staged_bat_cmd_temp_redirection(self) -> None:
        self.stage(
            "scripts/collect.bat",
            "@echo off\r\n"
            "echo collecting\r\n"
            'cmd.exe /c echo worker-log 1>>"%TEMP%\\worker.log" 2>&1\r\n',
        )
        result = self.run_hook()
        self.assert_blocked(result, "scripts/collect.bat", 3, "temp")

    def test_hook_blocks_staged_python_generated_command(self) -> None:
        self.stage(
            "scripts/provision.py",
            "import subprocess\n"
            "\n"
            "def install_task():\n"
            "    subprocess.run(\n"
            '        ["schtasks", "/create", "/tn", "GuardTest"], check=True\n'
            "    )\n",
        )
        result = self.run_hook()
        self.assert_blocked(result, "scripts/provision.py", 5, "scheduled task")

    def test_hook_allows_safe_read_only_commands_silently(self) -> None:
        self.stage(
            "scripts/inspect.ps1",
            "Get-ScheduledTask | Select-Object TaskName\n"
            "Get-ItemProperty 'HKLM:\\Software\\GuardTest'\n",
        )
        self.stage(
            "scripts/inspect.cmd",
            "@echo off\n"
            "schtasks /query /tn GuardTest\n"
            "reg query HKLM\\Software\\GuardTest\n"
            "sc query GuardTestSvc\n",
        )
        self.stage(
            "scripts/readonly_probe.py",
            "import subprocess\n"
            'subprocess.run(["schtasks", "/query"], check=False)\n',
        )
        self.assert_silent_pass(self.run_hook())

    def test_hook_ignores_docs_and_test_data_violations(self) -> None:
        self.stage(
            "docs/runbook.md",
            "Example only:\n"
            "schtasks /create /tn GuardTest /tr worker.py\n"
            "cmd.exe /c echo log > %TEMP%\\worker.log\n"
            "reg add HKCU\\Software\\GuardTest /v X /d 1\n",
        )
        self.stage(
            "tests/fixtures/deploy.ps1",
            'Register-ScheduledTask -TaskName "fixture"\n',
        )
        self.stage(
            "tests/lenovo_guard/test_guard.py",
            'SAMPLE = "schtasks /create /tn fixture"\n',
        )
        self.stage(
            "scripts/deploy.test.mjs",
            'const sample = "reg add HKCU\\\\Software\\\\Fixture";\n',
        )
        self.assert_silent_pass(self.run_hook())

    def test_hook_ignores_unstaged_violation_in_partially_staged_file(self) -> None:
        clean = 'Write-Output "v1"\nWrite-Output "staged safe change"\n'
        self.stage("scripts/ops.ps1", clean)
        # Working tree gains an unstaged persistence command; the index does not.
        self.write_file(
            "scripts/ops.ps1",
            clean + 'Register-ScheduledTask -TaskName "unstaged-only"\n',
        )
        self.assert_silent_pass(self.run_hook())

    def test_hook_blocks_staged_violation_removed_only_in_worktree(self) -> None:
        self.stage(
            "scripts/ops.ps1",
            'Write-Output "v1"\n'
            'Register-ScheduledTask -TaskName "staged-only"\n',
        )
        # Worktree repair without restaging must not hide the staged violation.
        self.write_file(
            "scripts/ops.ps1",
            'Write-Output "v1"\nWrite-Output "clean in worktree"\n',
        )
        result = self.run_hook()
        self.assert_blocked(result, "scripts/ops.ps1", 2, "scheduled task")

    def test_hook_ignores_untracked_violation(self) -> None:
        self.stage("scripts/clean.ps1", 'Write-Output "safe"\n')
        self.write_file(
            "scripts/untracked.ps1",
            'Register-ScheduledTask -TaskName "untracked-only"\n',
        )
        self.assert_silent_pass(self.run_hook())

    def test_hook_passes_after_violation_is_restaged_clean(self) -> None:
        self.stage(
            "scripts/ops.ps1",
            'Register-ScheduledTask -TaskName "staged-only"\n',
        )
        self.assert_blocked(self.run_hook(), "scripts/ops.ps1", 1, "scheduled task")
        self.stage("scripts/ops.ps1", 'Write-Output "fixed in index"\n')
        self.assert_silent_pass(self.run_hook())

    def test_hook_reports_each_staged_file_in_combined_review(self) -> None:
        self.stage("scripts/clean.ps1", 'Write-Output "safe"\n')
        self.stage(
            "scripts/generated_cmd.py",
            'cmd = "reg add HKCU\\\\Software\\\\GuardTest /v X /d 1"\n',
        )
        self.stage(
            "scripts/install.cmd",
            "@echo off\r\n"
            "New-Service -Name GuardTest -BinaryPathName worker.exe\r\n",
        )
        result = self.run_hook()
        self.assert_blocked(result, "scripts/generated_cmd.py", 1, "registry")
        output = result.stdout + result.stderr
        self.assertIn("scripts/install.cmd:2:", output)
        self.assertIn("service", output.lower())
        self.assertNotIn("scripts/clean.ps1", output)


if __name__ == "__main__":
    unittest.main()
