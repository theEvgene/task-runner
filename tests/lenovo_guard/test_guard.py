"""Offline staged scanner cases for scripts/lenovo_guard.py.

Only disposable Git repositories and inert text fixtures are used. No command
fixture is ever executed and nothing contacts Lenovo.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts" / "lenovo_guard.py"


class StagedGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lenovo-guard-")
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
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def stage(self, relative_path: str, content: str) -> None:
        target = self.repo / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        self.git("add", "--", relative_path)

    def run_guard(self) -> subprocess.CompletedProcess[str]:
        self.assertTrue(GUARD.is_file(), f"missing guard CLI: {GUARD}")
        return subprocess.run(
            [sys.executable, str(GUARD)],
            cwd=self.repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def assert_clean(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def assert_blocked(
        self,
        result: subprocess.CompletedProcess[str],
        path: str,
        line: int,
        reason: str,
    ) -> None:
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertRegex(
            output,
            rf"(?im){re.escape(path)}(?::|\s+line\s+){line}\b",
            output,
        )
        self.assertRegex(output, rf"(?i){reason}", output)

    def test_clean_staged_script_passes_silently(self) -> None:
        self.stage(
            "scripts/safe.py",
            "def main():\n    print('hello')\n",
        )
        self.assert_clean(self.run_guard())

    def test_no_staged_changes_passes_silently(self) -> None:
        self.stage("scripts/safe.py", "print('hello')\n")
        self.git("commit", "-qm", "base")
        self.assert_clean(self.run_guard())

    def test_powershell_scheduled_task_is_blocked(self) -> None:
        self.stage(
            "scripts/install.ps1",
            "# install helper\n"
            "$action = Get-Helper\n"
            "Register-ScheduledTask -TaskName 'TaskRunner' -Action $action\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/install.ps1", 3, r"scheduled.?task|schtasks")

    def test_powershell_registry_write_is_blocked(self) -> None:
        self.stage(
            "scripts/register.ps1",
            "Write-Host 'config'\n"
            "Set-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' "
            "-Name 'Worker' -Value 'C:\\worker.exe'\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/register.ps1", 2, r"registry|Run|autostart|persistence")

    def test_powershell_service_install_is_blocked(self) -> None:
        self.stage(
            "scripts/service.ps1",
            "$name = 'TaskRunner'\n"
            "New-Service -Name $name -BinaryPathName 'C:\\worker.exe'\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/service.ps1", 2, r"service")

    def test_bat_registry_write_is_blocked(self) -> None:
        self.stage(
            "scripts/register.bat",
            "@echo off\n"
            'reg add "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" '
            "/v Worker /d \"C:\\worker.exe\" /f\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/register.bat", 2, r"registry|reg(\.exe)? add|Run")

    def test_cmd_service_install_is_blocked(self) -> None:
        self.stage(
            "scripts/service.cmd",
            "@echo off\n"
            'sc.exe create TaskRunner binPath= "C:\\worker.exe" start= auto\n',
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/service.cmd", 2, r"service|sc(\.exe)? create")

    def test_bat_startup_autostart_is_blocked(self) -> None:
        self.stage(
            "scripts/autostart.bat",
            "@echo off\n"
            'copy /y worker.lnk "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\worker.lnk"\n',
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/autostart.bat", 2, r"autostart|startup|persistence")

    def test_cmd_temp_log_redirection_is_blocked(self) -> None:
        self.stage(
            "scripts/diagnose.cmd",
            "@echo off\n"
            "cmd.exe /c python scripts\\worker_operator.py stop > %TEMP%\\stop.log 2>&1\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/diagnose.cmd", 2, r"temp|redirect|log")

    def test_python_generated_schtasks_command_is_blocked(self) -> None:
        self.stage(
            "scripts/deploy.py",
            "import subprocess\n\n"
            "def install():\n"
            '    subprocess.run(["schtasks.exe", "/Create", "/TN", "TaskRunner", '
            '"/TR", "worker.exe", "/SC", "ONLOGON"])\n',
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/deploy.py", 4, r"scheduled.?task|schtasks")

    def test_python_generated_temp_redirect_is_blocked(self) -> None:
        self.stage(
            "scripts/recover.py",
            "COMMAND = r'cmd.exe /c python scripts\\worker_operator.py start > %TEMP%\\start.log 2>&1'\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/recover.py", 1, r"temp|redirect|log")

    def test_safe_reads_and_manual_restart_pass(self) -> None:
        self.stage(
            "scripts/diagnostics.ps1",
            "# read-only diagnostics only\n"
            "Get-ScheduledTask -TaskName 'TaskRunner' | Format-Table\n"
            "Get-Service -Name 'TaskRunner'\n"
            "Get-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run'\n"
            "Write-Host 'registry writes and scheduled tasks are banned'\n",
        )
        self.stage(
            "scripts/restart_worker.py",
            "COMMANDS = [\n"
            "    r'python scripts\\lenovo_worker\\worker_operator.py stop --config C:\\config.json',\n"
            "    r'python scripts\\lenovo_worker\\worker_operator.py start --config C:\\config.json',\n"
            "]\n",
        )
        self.assert_clean(self.run_guard())

    def test_docs_and_test_data_are_not_flagged(self) -> None:
        self.stage(
            "docs/lenovo-guide.md",
            "Never run `reg add HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run` "
            "or `Register-ScheduledTask` or `cmd.exe /c ... > %TEMP%\\log`.\n",
        )
        self.stage(
            "tests/fixtures/staged_cases.ps1",
            "Register-ScheduledTask -TaskName 'TaskRunner'\n"
            "New-Service -Name 'TaskRunner' -BinaryPathName 'C:\\worker.exe'\n"
            "cmd.exe /c echo hi > %TEMP%\\log.txt\n",
        )
        self.stage(
            "tests/fixtures/cases.py",
            "COMMANDS = ['schtasks /Create /TN TaskRunner', 'reg add HKCU\\\\Run']\n",
        )
        self.assert_clean(self.run_guard())

    def test_only_staged_content_is_scanned(self) -> None:
        self.stage("scripts/install.ps1", "Write-Host 'clean staged content'\n")
        target = self.repo / "scripts/install.ps1"
        target.write_text(
            "Register-ScheduledTask -TaskName 'TaskRunner'\n",
            encoding="utf-8",
            newline="\n",
        )
        self.assert_clean(self.run_guard())

    def test_unstaged_violation_is_ignored(self) -> None:
        self.stage("scripts/safe.py", "print('hello')\n")
        (self.repo / "scripts/extra.ps1").write_text(
            "Register-ScheduledTask -TaskName 'TaskRunner'\n",
            encoding="utf-8",
            newline="\n",
        )
        self.assert_clean(self.run_guard())


if __name__ == "__main__":
    unittest.main()
