"""Offline regressions for generated commands and safe read-only queries.

These cases only stage inert text into disposable Git repositories and run
``scripts/lenovo_guard.py`` against the index. No fixture command is executed,
and nothing contacts Lenovo.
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


class GeneratedAndSafeReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lenovo-guard-generated-")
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

    def test_multiline_python_schtasks_argv_is_blocked(self) -> None:
        self.stage(
            "scripts/provision.py",
            "import subprocess\n"
            "\n"
            "def install_task():\n"
            "    subprocess.run(\n"
            "        [\n"
            '            "schtasks.exe",\n'
            '            "/Create",\n'
            '            "/TN", "TaskRunner",\n'
            '            "/TR", "worker.exe",\n'
            "        ],\n"
            "        check=True,\n"
            "    )\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/provision.py", 6, r"scheduled.?task|schtasks")

    def test_multiline_python_registry_argv_is_blocked(self) -> None:
        self.stage(
            "scripts/register.py",
            "COMMAND = [\n"
            '    "reg",\n'
            '    "add",\n'
            '    "HKCU\\\\Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Run",\n'
            '    "/v", "Worker",\n'
            "]\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/register.py", 2, r"registry")

    def test_multiline_python_cmd_temp_redirect_is_blocked(self) -> None:
        self.stage(
            "scripts/recover.py",
            "COMMAND = (\n"
            '    "cmd.exe /c "\n'
            '    "python scripts\\\\worker_operator.py start "\n'
            '    "> %TEMP%\\\\start.log 2>&1"\n'
            ")\n",
        )
        result = self.run_guard()
        self.assert_blocked(result, "scripts/recover.py", 2, r"temp|redirect|log")

    def test_multiline_python_safe_restart_argv_passes(self) -> None:
        self.stage(
            "scripts/restart_worker.py",
            "COMMANDS = [\n"
            "    [\n"
            '        "python",\n'
            '        "scripts\\\\lenovo_worker\\\\worker_operator.py",\n'
            '        "stop",\n'
            "    ],\n"
            "    [\n"
            '        "python",\n'
            '        "scripts\\\\lenovo_worker\\\\worker_operator.py",\n'
            '        "start",\n'
            "    ],\n"
            "]\n",
        )
        self.assert_clean(self.run_guard())

    def test_safe_wmi_subscription_queries_pass(self) -> None:
        self.stage(
            "scripts/inspect_wmi.ps1",
            "Get-WmiObject -Namespace root/subscription -Class __EventFilter | Format-List\n"
            "Get-CimInstance -Namespace root/subscription -ClassName CommandLineEventConsumer\n"
            'Get-WmiObject -Query "SELECT * FROM ActiveScriptEventConsumer"\n'
            "Get-CimInstance Win32_Service -Filter \"Name='GuardTest'\"\n",
        )
        self.assert_clean(self.run_guard())

    def test_safe_registry_reads_and_exports_pass(self) -> None:
        self.stage(
            "scripts/read_registry.ps1",
            "Get-ItemProperty -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' "
            "| Format-List\n"
            "Get-ChildItem -Path 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' "
            "| Select-Object Name\n",
        )
        self.stage(
            "scripts/read_registry.cmd",
            "@echo off\n"
            "reg query HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\n"
            "reg save HKCU\\Software\\GuardTest C:\\Users\\Public\\guard-test.hiv /y\n",
        )
        self.stage(
            "scripts/read_registry.py",
            "import winreg\n"
            "\n"
            "with winreg.OpenKey(\n"
            '    winreg.HKEY_CURRENT_USER, r"Software\\GuardTest", 0, winreg.KEY_READ\n'
            ") as key:\n"
            '    value, kind = winreg.QueryValueEx(key, "Worker")\n'
            'export_key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\\GuardTest")\n'
            'winreg.SaveKey(export_key, r"C:\\Users\\Public\\guard-test.hiv")\n',
        )
        self.assert_clean(self.run_guard())

    def test_safe_startup_path_read_redirected_to_stdout_passes(self) -> None:
        self.stage(
            "scripts/read_startup.ps1",
            'Get-ChildItem "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\\Startup" '
            "2>&1 | Select-Object Name\n",
        )
        self.stage(
            "scripts/read_startup.cmd",
            "@echo off\n"
            'dir "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup" 2>&1\n',
        )
        self.assert_clean(self.run_guard())


if __name__ == "__main__":
    unittest.main()
