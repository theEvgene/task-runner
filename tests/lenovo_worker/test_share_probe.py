"""Fast fixture-only tests for the bounded SMB share probe (stdlib, unittest)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))

import share_probe  # noqa: E402


class ShareProbeTests(unittest.TestCase):
    SECRET = "fixture-super-secret-9z"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pw = self.root / "pw.txt"
        self.pw.write_text(self.SECRET + "\r\n", encoding="utf-8")
        self.smb = {"unc": "\\\\HOST\\Share", "username": "DOMAIN\\user",
                    "passwordFile": str(self.pw)}

    def _run_probe(self, smb: dict, *, stdout: str = "", stderr: str = "",
                   returncode: int = 0, timeout: bool = False,
                   os_error: OSError | None = None):
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            script_path = Path(cmd[cmd.index("-File") + 1])
            captured["cmd"] = cmd
            captured["script"] = script_path.read_text(encoding="utf-8-sig")
            captured["kwargs"] = kwargs
            if timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0),
                                                output=b"partial", stderr=b"")
            if os_error is not None:
                raise os_error
            return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

        with mock.patch.object(share_probe.subprocess, "run", side_effect=fake_run):
            result = share_probe.connect_share(smb)
        return result, captured

    def test_unavailable_unc_is_map_failed_with_safe_diagnostics(self) -> None:
        result, _ = self._run_probe(
            self.smb,
            stdout="MAP-FAILED:The network path \\\\HOST\\Share was not found\n",
            returncode=11)
        self.assertEqual(result["shareStatus"], "MAP-FAILED")
        self.assertIs(result["shareVisible"], False)
        diag = result["shareDiagnostic"]
        self.assertEqual(diag["exitCode"], 11)
        self.assertEqual(diag["errorType"], "map-failed")
        self.assertIsNone(diag["win32Code"])
        blob = json.dumps(result)
        self.assertNotIn("HOST", blob)
        self.assertNotIn("Share", blob)
        self.assertIn("<redacted-path>", result["shareDetail"])

    def test_auth_failure_keeps_structured_error_code(self) -> None:
        diag_line = ('DIAG:{"stage":"map","errorType":"access-denied",'
                     '"win32Code":1326,"message":"The user name or password is incorrect."}')
        result, _ = self._run_probe(
            self.smb, stdout=f"AUTH-DENIED\n{diag_line}\n", returncode=10)
        self.assertEqual(result["shareStatus"], "AUTH-DENIED")
        self.assertIsNone(result["shareVisible"])
        diag = result["shareDiagnostic"]
        self.assertEqual(diag["stage"], "map")
        self.assertEqual(diag["errorType"], "access-denied")
        self.assertEqual(diag["win32Code"], 1326)
        self.assertEqual(diag["exitCode"], 10)

    def test_module_import_is_explicit_and_reported(self) -> None:
        diag_line = ('DIAG:{"stage":"module-import","errorType":"module-load",'
                     '"win32Code":126,"message":"The \'ConvertTo-SecureString\' command '
                     'was found in the module \'Microsoft.PowerShell.Security\', but the '
                     'module could not be loaded."}')
        result, captured = self._run_probe(
            self.smb,
            stdout=f"MAP-FAILED:required PowerShell module could not be loaded\n{diag_line}\n",
            returncode=13)
        script = captured["script"]
        self.assertIn("$ErrorActionPreference = 'Stop'", script)
        self.assertIn("Import-Required 'Microsoft.PowerShell.Security'", script)
        self.assertIn("Import-Required 'SmbShare'", script)
        self.assertIn("-Persistent $false", script)
        self.assertNotIn("cmd.exe", script)
        self.assertEqual(result["shareStatus"], "MAP-FAILED")
        diag = result["shareDiagnostic"]
        self.assertEqual(diag["stage"], "module-import")
        self.assertEqual(diag["errorType"], "module-load")
        self.assertEqual(diag["win32Code"], 126)
        self.assertEqual(diag["exitCode"], 13)
        self.assertIn("ConvertTo-SecureString", diag["detail"])

    def test_slashes_are_normalized_and_literals_escaped(self) -> None:
        smb = dict(self.smb, unc="//HOST/C$/sub//", username="DOM\\o'wner")
        _, captured = self._run_probe(smb, stdout="MAPPED:\\\\HOST\\C$\\sub\n")
        script = captured["script"]
        self.assertIn("$unc = '\\\\HOST\\C$\\sub'", script)
        self.assertIn("$user = 'DOM\\o''wner'", script)
        # Single-quoted literals never interpolate '$' or double quotes.
        self.assertNotIn('"\\\\HOST', script)
        self.assertNotIn(self.SECRET, script)
        self.assertIn(str(self.pw), script)

    def test_timeout_returns_structured_diagnostic(self) -> None:
        result, _ = self._run_probe(self.smb, timeout=True)
        self.assertEqual(result["shareStatus"], "MAP-FAILED")
        self.assertIs(result["shareVisible"], False)
        diag = result["shareDiagnostic"]
        self.assertEqual(diag["errorType"], "timeout")
        self.assertIsNone(diag["exitCode"])
        self.assertIn("timed out", diag["detail"])
        self.assertIn("timed out", result["shareDetail"])

    def test_stderr_is_kept_separate_from_stdout_token(self) -> None:
        result, _ = self._run_probe(
            self.smb, stdout="MAPPED:\\\\HOST\\Share\n",
            stderr="WARNING: something harmless\n", returncode=0)
        self.assertEqual(result["shareStatus"], "MAPPED")
        self.assertIs(result["shareVisible"], True)

        result, _ = self._run_probe(
            self.smb, stdout="",
            stderr="Get-Content : bad file C:\\Users\\owner\\.secrets\\pw.txt\n",
            returncode=1)
        self.assertEqual(result["shareStatus"], "UNOBSERVED")
        self.assertIsNone(result["shareVisible"])
        diag = result["shareDiagnostic"]
        self.assertEqual(diag["errorType"], "powershell-stderr")
        self.assertEqual(diag["exitCode"], 1)
        blob = json.dumps(result)
        for needle in ("Users", "owner", ".secrets"):
            self.assertNotIn(needle, blob, blob)
        self.assertLessEqual(len(diag["detail"]), 200)

    def test_secret_and_private_paths_are_redacted_everywhere(self) -> None:
        diag_line = json.dumps({
            "stage": "map",
            "errorType": "map-failed",
            "win32Code": 53,
            "message": (f"Access is denied for {self.SECRET} at \\\\HOST\\Share\\hidden "
                        f"via {self.pw}"),
        })
        result, captured = self._run_probe(
            self.smb,
            stdout=(f"MAP-FAILED:Access is denied for {self.SECRET} "
                    f"at \\\\HOST\\Share\\hidden\nDIAG:{diag_line}\n"),
            returncode=11)
        blob = json.dumps(result)
        self.assertNotIn(self.SECRET, blob)
        self.assertNotIn("HOST", blob)
        self.assertNotIn("hidden", blob)
        self.assertNotIn(str(self.pw), blob)
        self.assertIn("<redacted-secret>", blob)
        self.assertEqual(result["shareDiagnostic"]["win32Code"], 53)
        self.assertNotIn(self.SECRET, captured["script"])

    def test_generated_script_is_powershell_parseable(self) -> None:
        script = share_probe._build_script("\\\\HOST\\Share", "DOMAIN\\user", self.pw)
        temp_script = self.root / "probe.ps1"
        temp_script.write_text(script, encoding="utf-8-sig")
        checker = (
            "$tokens=$null; $errors=$null; "
            "[System.Management.Automation.Language.Parser]::ParseFile("
            f"'{str(temp_script).replace(chr(39), chr(39) * 2)}', [ref]$tokens, "
            "[ref]$errors) > $null; "
            "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.Message }; exit 1 }"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", checker],
                capture_output=True, text=True, timeout=30, check=False)
        except FileNotFoundError:
            self.skipTest("powershell not available")
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)


if __name__ == "__main__":
    unittest.main()
