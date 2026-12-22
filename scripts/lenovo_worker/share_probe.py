"""Bounded SMB share probe for the Lenovo launcher (stdlib only).

Returns observations, never conclusions: the caller classifies them in
``reasons.py``. The password travels only inside a transient PowerShell
``-File`` script that reads it from the local credential file, so it never
appears in process args, stdout, stderr, logs, or receipts. Nothing here
creates, retries, kills, or changes a share, credential, or host setting.

``fixtureLocalDir`` verifies a local directory (fixtures only) and never
touches SMB. The real path maps the existing share with a non-persistent
mapping (``-Persistent $false``) and reads the probe's own token plus exit
code.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import reasons  # noqa: E402  (sibling helper, same delivery)

PROBE_TIMEOUT_SECONDS = 120

_PS_SCRIPT = r"""$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
$unc = __UNC__
$user = __USER__
$pwFile = __PWFILE__

function ConvertTo-JsonString([string]$value) {
  if ($null -eq $value) { return '' }
  $text = [string]$value
  $text = $text.Replace('\', '\\')
  $text = $text.Replace('"', '\"')
  $text = $text.Replace("`r", '\r')
  $text = $text.Replace("`n", '\n')
  $text = $text.Replace("`t", '\t')
  return $text
}

function Write-Diag([string]$stage, [string]$errorType, $win32Code, [string]$message) {
  $code = 'null'
  if ($null -ne $win32Code) { $code = [string][int]$win32Code }
  $line = 'DIAG:{"stage":"' + (ConvertTo-JsonString $stage) +
    '","errorType":"' + (ConvertTo-JsonString $errorType) +
    '","win32Code":' + $code +
    ',"message":"' + (ConvertTo-JsonString $message) + '"}'
  Write-Output $line
}

function Get-Win32Code($errorRecord) {
  try {
    $exception = $errorRecord.Exception
    while ($null -ne $exception) {
      if ($exception -is [System.ComponentModel.Win32Exception]) {
        return [int]$exception.NativeErrorCode
      }
      if ($null -ne $exception.InnerException) { $exception = $exception.InnerException }
      else { break }
    }
  } catch { }
  return $null
}

function Test-Visible([string]$path) {
  try {
    return [bool](Test-Path -LiteralPath $path -ErrorAction SilentlyContinue)
  } catch {
    return $false
  }
}

function Import-Required([string]$name) {
  try {
    Import-Module -Name $name -ErrorAction Stop -WarningAction SilentlyContinue
    return
  } catch {
    $candidate = Join-Path $PSHOME ('Modules\' + $name + '\' + $name + '.psd1')
    if (Test-Path -LiteralPath $candidate -ErrorAction SilentlyContinue) {
      Import-Module -Name $candidate -ErrorAction Stop -WarningAction SilentlyContinue
      return
    }
    throw
  }
}

if (Test-Visible $unc) { Write-Output ('ALREADY:' + $unc); exit 0 }

try {
  Import-Required 'Microsoft.PowerShell.Security'
  Import-Required 'SmbShare'
} catch {
  $msg = ([string]$_.Exception.Message) -replace "\r?\n", ' '
  Write-Output 'MAP-FAILED:required PowerShell module could not be loaded'
  Write-Diag 'module-import' 'module-load' (Get-Win32Code $_) $msg
  exit 13
}

try {
  $pwRaw = Get-Content -Raw -LiteralPath $pwFile -ErrorAction Stop
} catch {
  $msg = ([string]$_.Exception.Message) -replace "\r?\n", ' '
  Write-Output 'BAD-CREDENTIAL-FILE'
  Write-Diag 'credential-file' 'credential-file-unreadable' (Get-Win32Code $_) $msg
  exit 12
}
if ($null -eq $pwRaw -or $pwRaw.Trim().Length -eq 0) {
  Write-Output 'BAD-CREDENTIAL-FILE'
  Write-Diag 'credential-file' 'credential-file-empty' $null 'credential file holds no password'
  exit 12
}
# Same normalization as _read_password (first line, trimmed) so a trailing
# CRLF written by any editor matches the fixture check. The plaintext lives
# only in this transient script, never in process args, stdout, stderr,
# logs, or receipts.
$pwPlain = (($pwRaw -split "\r?\n")[0]).Trim()
try {
  $sec = ConvertTo-SecureString -String $pwPlain -AsPlainText -Force
  $pwPlain = $null
  $cred = New-Object System.Management.Automation.PSCredential($user, $sec)
  $null = New-SmbMapping -RemotePath $unc -UserName $user -Password $cred.GetNetworkCredential().Password -Persistent $false -ErrorAction Stop
} catch [System.UnauthorizedAccessException] {
  $msg = ([string]$_.Exception.Message) -replace "\r?\n", ' '
  Write-Output 'AUTH-DENIED'
  Write-Diag 'map' 'access-denied' (Get-Win32Code $_) $msg
  exit 10
} catch {
  $msg = ([string]$_.Exception.Message) -replace "\r?\n", ' '
  $code = Get-Win32Code $_
  $type = 'map-failed'
  if ($code -in @(5, 86, 1326, 1330, 1909) -or
      $msg -match 'password is incorrect|user name or password|Access is denied|logon failure') {
    $type = 'access-denied'
  }
  if ($type -eq 'access-denied') {
    Write-Output 'AUTH-DENIED'
    Write-Diag 'map' $type $code $msg
    exit 10
  }
  Write-Output ('MAP-FAILED:' + $msg)
  Write-Diag 'map' $type $code $msg
  exit 11
}
$pwPlain = $null
if (Test-Visible $unc) { Write-Output ('MAPPED:' + $unc); exit 0 }
Write-Output 'MAP-FAILED:unreachable after mapping'
Write-Diag 'verify' 'path-not-visible' $null 'share path not visible after mapping'
exit 11
"""


def _read_password(password_file: Path) -> str:
    try:
        text = password_file.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise reasons.Refusal(
            "smb-credential-file-invalid",
            "bad credentials: credential file unreadable") from error
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines:
        raise reasons.Refusal("smb-credential-file-invalid",
                              "bad credentials: credential file holds no password")
    if len(lines) > 1:
        raise reasons.Refusal("smb-credential-file-invalid",
                              "bad credentials: credential file must hold a single line")
    return lines[0]


def _normalize_unc(path: object) -> str:
    """Normalize forward slashes and duplicate/trailing separators in a UNC path."""

    text = str(path or "").strip().replace("/", "\\")
    if not text:
        return ""
    if text.startswith("\\\\"):
        rest = text[2:]
        while "\\\\" in rest:
            rest = rest.replace("\\\\", "\\")
        rest = rest.strip("\\")
        return "\\\\" + rest
    return text.rstrip("\\")


def _ps_literal(value: object) -> str:
    """Return one PowerShell single-quoted literal (no interpolation, quote-doubled)."""

    return "'" + str(value).replace("'", "''") + "'"


def _build_script(unc: str, username: str, password_file: Path) -> str:
    return (_PS_SCRIPT
            .replace("__UNC__", _ps_literal(unc))
            .replace("__USER__", _ps_literal(username))
            .replace("__PWFILE__", _ps_literal(str(password_file))))


def _safe_text(text: object, secret: str = "", limit: int = 200) -> str:
    value = str(text or "")
    if secret:
        value = value.replace(secret, "<redacted-secret>")
    value = reasons.sanitize(value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def _decode(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _parse_diag(lines: list[str]) -> dict:
    for line in reversed(lines):
        if line.startswith("DIAG:"):
            try:
                parsed = json.loads(line[5:])
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return {}


def _diagnostic(stage: str, error_type: str, win32_code: object,
                detail: object, exit_code: int | None, secret: str = "") -> dict:
    code: int | None = None
    if isinstance(win32_code, bool):
        code = None
    elif isinstance(win32_code, int):
        code = win32_code
    elif isinstance(win32_code, str) and win32_code.strip().lstrip("-").isdigit():
        code = int(win32_code.strip())
    return {
        "stage": _safe_text(stage, secret, 48) or "probe",
        "errorType": _safe_text(error_type, secret, 48) or "unknown",
        "win32Code": code,
        "exitCode": exit_code if isinstance(exit_code, int) else None,
        "detail": _safe_text(detail, secret, 200),
    }


def _failure(status: str, visible: bool | None, diagnostic: dict,
             detail: str = "", secret: str = "") -> dict:
    result: dict = {"shareStatus": status, "shareVisible": visible,
                    "shareDiagnostic": diagnostic}
    if detail:
        result["shareDetail"] = _safe_text(detail, secret, 120)
    return result


def connect_share(smb: dict) -> dict:
    """Make the existing share visible and return probe observations only."""

    if not isinstance(smb, dict):
        raise reasons.Refusal("config-invalid", "smb must be an object")
    fixture = smb.get("fixtureLocalDir")
    password_file = smb.get("passwordFile")
    if fixture:
        local = Path(str(fixture))
        if not local.is_dir():
            return {"shareStatus": "MAP-FAILED", "shareVisible": False}
        expected = smb.get("fixtureRequirePassword")
        if expected is not None:
            if not password_file:
                return {"shareStatus": "BAD-CREDENTIAL-FILE", "shareVisible": None}
            if _read_password(Path(str(password_file))) != str(expected):
                return {"shareStatus": "AUTH-DENIED", "shareVisible": None}
        return {"shareStatus": "MAPPED", "shareVisible": True}
    unc = _normalize_unc(smb.get("unc"))
    username = str(smb.get("username") or "")
    if not unc or len([part for part in unc.split("\\") if part]) < 2 \
            or not username or not password_file:
        raise reasons.Refusal("config-invalid", "smb needs unc, username and passwordFile")
    secret = _read_password(Path(str(password_file)))
    if len(secret) > 256:
        raise reasons.Refusal("smb-credential-file-invalid",
                              "bad credentials: credential file malformed")
    script = _build_script(unc, username, Path(str(password_file)))
    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False,
                                     encoding="utf-8-sig", newline="\r\n") as handle:
        handle.write(script)
        script_path = handle.name
    try:
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", script_path],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=PROBE_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as error:
            diag = _diagnostic(
                "probe", "timeout", None,
                f"share probe timed out after {PROBE_TIMEOUT_SECONDS}s",
                None, secret)
            return _failure("MAP-FAILED", False, diag,
                            f"MAP-FAILED:probe timed out after {PROBE_TIMEOUT_SECONDS}s",
                            secret)
        except OSError as error:
            diag = _diagnostic("spawn", "powershell-unavailable", None,
                               error, None, secret)
            return _failure("MAP-FAILED", False, diag,
                            "MAP-FAILED:powershell could not be started", secret)
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass
    stdout_lines = [line.strip() for line in _decode(completed.stdout).splitlines()
                    if line.strip()]
    stderr_text = _decode(completed.stderr).strip()
    token_lines = [line for line in stdout_lines if not line.startswith("DIAG:")]
    first = token_lines[0] if token_lines else ""
    status = reasons.share_status(first, completed.returncode)
    diag_raw = _parse_diag(stdout_lines)
    diag_code = diag_raw.get("win32Code")
    diag_stage = str(diag_raw.get("stage") or "probe")
    diag_type = str(diag_raw.get("errorType") or "")
    diag_message = str(diag_raw.get("message") or "")
    if status == "MAPPED":
        return {"shareStatus": "MAPPED", "shareVisible": True}
    if status == "MAP-FAILED":
        if not diag_type:
            diag_type = "map-failed"
        detail = diag_message or first
        diagnostic = _diagnostic(diag_stage, diag_type, diag_code, detail,
                                 completed.returncode, secret)
        return _failure("MAP-FAILED", False, diagnostic,
                        first if first.startswith("MAP-FAILED:") else
                        f"MAP-FAILED:{diagnostic['detail']}", secret)
    if status in ("AUTH-DENIED", "BAD-CREDENTIAL-FILE"):
        if not diag_type:
            diag_type = ("access-denied" if status == "AUTH-DENIED"
                         else "credential-file-invalid")
            diag_stage = "map" if status == "AUTH-DENIED" else "credential-file"
        diagnostic = _diagnostic(diag_stage, diag_type, diag_code,
                                 diag_message or first, completed.returncode, secret)
        return _failure(status, None, diagnostic, "", secret)
    # An unexpected token is not evidence for any specific cause.
    if not diag_type:
        diag_type = "powershell-stderr" if stderr_text else "unobserved-output"
        diag_stage = "probe"
    detail = diag_message or stderr_text or first
    diagnostic = _diagnostic(diag_stage, diag_type, diag_code, detail,
                             completed.returncode, secret)
    return _failure("UNOBSERVED", None, diagnostic)
