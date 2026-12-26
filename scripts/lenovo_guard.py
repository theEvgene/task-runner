#!/usr/bin/env python3
"""Staged Lenovo-operations guard (t-worker-lenovo-guard/1).

Silently checks staged executable changes for Lenovo persistence and
background-command violations: scheduled tasks, registry writes, service
installs, autostart mechanisms, and cmd.exe /c log redirection to %TEMP%.
Documentation, test data, and read-only commands are not blocked.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass
from typing import Iterable

CODE_EXTENSIONS = {
    ".ps1", ".psm1", ".psd1", ".bat", ".cmd", ".py", ".sh",
    ".vbs", ".vbe", ".js", ".mjs", ".cjs", ".ts", ".reg",
}
_EXCLUDED_DIRS = {
    "docs", "tests", "test", "testdata", "fixtures", "node_modules", ".git",
}

_REASON_TASK = "scheduled task creation (schtasks/Register-ScheduledTask)"
_REASON_REG = "registry write (reg add/registry cmdlet/winreg)"
_REASON_SERVICE = "service install/modification (sc create/New-Service)"
_REASON_AUTOSTART = "autostart/persistence (Startup/Run/WMI)"
_REASON_CMD_TEMP = "cmd.exe /c log redirection to %TEMP%"

_STARTUP_MARKERS = (
    r"(?:Start Menu[\\/]+Programs[\\/]+Startup"
    r"|shell:(?:common[\s]+)?startup"
    r"|SpecialFolder\.Startup"
    r"|GetFolderPath\([^)\r\n]*Startup"
    r"|StartupApproved"
    r"|CurrentVersion[\\/]+Run(?:Once)?)"
)
_WRITE_VERBS = (
    r"(?:Copy-Item|Move-Item|New-Item|Set-Content|Add-Content|Out-File"
    r"|CreateShortcut|Set-ItemProperty|New-ItemProperty"
    r"|reg(?:\.exe)?[\"']?\s*,?\s*[\"']?(?:add|import)"
    r"|SetValueEx|SetValue|CreateKey|RegSetValueEx"
    r"|copy|xcopy|robocopy|mklink|shutil\.(?:copy\w*|move)"
    r"|os\.(?:link|symlink)|ln\s+-s)"
)
_REDIRECT_WRITE = r"(?:\d?>>?(?!&\d))[^\r\n]*"
_WMI_CLASSES = (
    r"(?:__EventFilter|CommandLineEventConsumer|ActiveScriptEventConsumer)"
)
_WMI_WRITE_VERBS = (
    r"(?:Set-WmiInstance|Set-CimInstance|New-CimInstance"
    r"|Invoke-CimMethod|Invoke-WmiMethod"
    r"|CreateInstance|PutInstance|SpawnInstance_|Put_)"
)

PATTERNS = [
    (_REASON_TASK, re.compile(
        r"\bschtasks(?:\.exe)?\b[^\r\n]*?/create\b"
        r"|\bRegister-ScheduledTask\b"
        r"|\bNew-ScheduledTask(?:Action|Trigger|Settings|Principal)?\b"
        r"|\bRegisterTaskDefinition\b", re.I)),
    (_REASON_REG, re.compile(
        r"\breg(?:\.exe)?\b[\"']?\s*,?\s*[\"']?"
        r"(?:add|delete|import|restore|load|unload|copy)\b"
        r"|\b(?:Set|New|Remove|Clear|Rename)-Item(?:Property)?\b"
        r"[^\r\n]*(?:HKLM|HKCU|HKCR|HKU|HKCC|HKEY_|Registry::)"
        r"|\bregedit(?:\.exe)?\b[^\r\n]*(?:/s\b|/i\b|\.reg\b)"
        r"|\b_?winreg\s*\.\s*(?:SetValue|SetValueEx|CreateKey|CreateKeyEx"
        r"|DeleteKey|DeleteKeyEx|DeleteValue|DeleteValueEx|LoadKey"
        r"|RestoreKey|ReplaceKey)\b"
        r"|\bReg(?:SetValue|SetValueEx|CreateKey|CreateKeyEx|DeleteKey"
        r"|DeleteValue|LoadKey|RestoreKey)\b"
        r"|^\s*(?:Windows Registry Editor|\[HKEY_)", re.I)),
    (_REASON_SERVICE, re.compile(
        r"\bsc(?:\.exe)?\b[\"']?\s*,?\s*[\"']?(?:create|config|failure)\b"
        r"|\bNew-Service\b"
        r"|\bInstallUtil(?:\.exe)?\b"
        r"|\bnssm(?:\.exe)?\s+install\b"
        r"|\bwin32serviceutil\.InstallService\b"
        r"|\b(?:CreateService|ChangeServiceConfig)[AW]?\b", re.I)),
    (_REASON_AUTOSTART, re.compile(
        rf"(?:{_WRITE_VERBS})[^\r\n]*{_STARTUP_MARKERS}"
        rf"|{_STARTUP_MARKERS}[^\r\n]*(?:{_WRITE_VERBS})"
        rf"|{_REDIRECT_WRITE}{_STARTUP_MARKERS}"
        r"|\bRegister-(?:WmiEvent|CimIndicationEvent)\b"
        rf"|\b{_WMI_WRITE_VERBS}\b[^\r\n]*\b{_WMI_CLASSES}\b"
        rf"|\b{_WMI_CLASSES}\b[^\r\n]*\b{_WMI_WRITE_VERBS}\b",
        re.I)),
]

_CMD_RE = re.compile(r"(?i)(?<![\w.-])cmd(?:\.exe)?(?![\w.-])")
_CMD_C_RE = re.compile(r"(?i)(?:^|[\s\"'=(,])/c(?=$|[\s\"',)])")
_TEMP_RE = re.compile(
    r"(?i)(?:%TEMP%|%TMP%|\$env:(?:TEMP|TMP)\b|\$\{env:(?:TEMP|TMP)\}"
    r"|!TEMP!|!TMP!|os\.environ(?:\.get)?\s*[\[(]\s*['\"](?:TEMP|TMP)"
    r"|getenv\s*\(\s*['\"](?:TEMP|TMP)|\btempfile\.gettempdir\b"
    r"|GetTempPath|AppData[\\/]+Local[\\/]+Temp\b|[\\/]Temp[\\/]"
    r"|\b(?:temp|tmp)(?:[_-]?(?:dir|path|file|log))?\b)"
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    reason: str
    text: str
    end_line: int | None = None


def _normalize(path: str) -> str:
    return path.replace("\\", "/")


def is_excluded(path: str) -> bool:
    if not path:
        return False
    parts = _normalize(path).split("/")
    if any(part.lower() in _EXCLUDED_DIRS for part in parts[:-1]):
        return True
    base = parts[-1].lower()
    if base.startswith("test_") or ".test." in base or ".spec." in base:
        return True
    return parts[-1].lower().rsplit(".", 1)[-1] not in {
        ext.lstrip(".") for ext in CODE_EXTENSIONS
    }


def _is_comment(line: str, ext: str) -> bool:
    stripped = line.lstrip()
    if not stripped:
        return True
    if ext in {".ps1", ".psm1", ".psd1", ".py", ".sh", ".reg"}:
        return stripped.startswith("#") or (
            ext in {".ps1", ".psm1", ".psd1"} and stripped.startswith("<#")
        )
    if ext in {".bat", ".cmd"}:
        return re.match(r"(?i)^(?:@?rem(?:\s|$)|::)", stripped) is not None
    return False


def scan_line(line: str) -> list[str]:
    reasons: list[str] = []
    if _CMD_RE.search(line) and _CMD_C_RE.search(line) and ">" in line:
        redirect = line[line.index(">"):]
        if _TEMP_RE.search(redirect):
            reasons.append(_REASON_CMD_TEMP)
    for reason, pattern in PATTERNS:
        if reason not in reasons and pattern.search(line):
            reasons.append(reason)
    return reasons


def _python_logical_lines(text: str) -> list[tuple[str, list[int]]]:
    logical_lines: list[tuple[str, list[int]]] = []
    chars: list[str] = []
    line_map: list[int] = []
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    for token in tokens:
        if token.type == tokenize.NEWLINE:
            if chars:
                logical_lines.append(("".join(chars), line_map))
                chars = []
                line_map = []
            continue
        if token.type in {
            tokenize.ENCODING,
            tokenize.NL,
            tokenize.COMMENT,
            tokenize.INDENT,
            tokenize.DEDENT,
            tokenize.ENDMARKER,
        }:
            continue
        if chars:
            chars.append(" ")
            line_map.append(token.start[0])
        row = token.start[0]
        for char in token.string:
            if char == "\r":
                continue
            chars.append(" " if char == "\n" else char)
            line_map.append(row)
            if char == "\n":
                row += 1
    if chars:
        logical_lines.append(("".join(chars), line_map))
    return logical_lines


def scan_text(text: str, path: str = "") -> list[Violation]:
    if path:
        normalized = _normalize(path)
        if normalized == "scripts/lenovo_guard.py" or is_excluded(path):
            return []
    ext = os.path.splitext(path)[1].lower()
    violations: list[Violation] = []
    source_lines = text.splitlines()

    def reason_span(reason: str, line: str) -> tuple[int, int]:
        if reason == _REASON_CMD_TEMP:
            starts = [
                match.start()
                for match in (_CMD_RE.search(line), _CMD_C_RE.search(line))
                if match is not None
            ]
            redirect_at = line.find(">")
            temp_match = (
                _TEMP_RE.search(line[redirect_at:]) if redirect_at != -1 else None
            )
            if starts and temp_match is not None:
                return min(starts), redirect_at + temp_match.end()
        for pattern_reason, pattern in PATTERNS:
            if pattern_reason == reason:
                match = pattern.search(line)
                if match is not None:
                    return match.start(), match.end()
        return 0, len(line)

    if ext == ".py":
        try:
            logical_lines = _python_logical_lines(text)
        except (IndentationError, tokenize.TokenError):
            logical_lines = None
        if logical_lines is not None:
            for logical, line_map in logical_lines:
                if not line_map:
                    continue
                groups: dict[tuple[int, int], list[str]] = {}
                for reason in scan_line(logical):
                    start, end = reason_span(reason, logical)
                    line = line_map[min(start, len(line_map) - 1)]
                    end_line = line_map[
                        min(max(end - 1, start), len(line_map) - 1)
                    ]
                    if end_line < line:
                        end_line = line
                    reasons = groups.setdefault((line, end_line), [])
                    if reason not in reasons:
                        reasons.append(reason)
                for (line, end_line), reasons in groups.items():
                    if 0 < line <= len(source_lines):
                        display = " ".join(source_lines[line - 1:end_line])
                    else:
                        display = logical
                    violations.append(
                        Violation(
                            path, line, "; ".join(reasons), display,
                            end_line=end_line,
                        )
                    )
            return violations

    in_ps_block = False
    for number, line in enumerate(source_lines, start=1):
        if ext in {".ps1", ".psm1", ".psd1"}:
            if in_ps_block:
                if "#>" in line:
                    in_ps_block = False
                continue
            if "<#" in line and not line.lstrip().startswith("#"):
                in_ps_block = "#>" not in line[line.index("<#") + 2:]
                continue
        if _is_comment(line, ext):
            continue
        reasons = scan_line(line)
        if reasons:
            violations.append(
                Violation(
                    path, number, "; ".join(reasons), line, end_line=number
                )
            )
    return violations


def _git(args: Iterable[str], cwd: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message or f"git {' '.join(args)} failed")
    return proc.stdout.decode("utf-8", errors="replace")


def staged_paths(cwd: str | None = None) -> list[str]:
    output = _git(
        ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        cwd=cwd,
    )
    return [entry for entry in output.split("\0") if entry]


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)


def staged_changed_lines(path: str, cwd: str | None = None) -> set[int] | None:
    """Return staged added/changed line numbers; None means every line (new file)."""
    added = _git(
        ["diff", "--cached", "--name-only", "--diff-filter=A", "-z", "--", path],
        cwd=cwd,
    )
    if added.strip("\0"):
        return None
    diff = _git(
        [
            "diff", "--cached", "--unified=0", "--no-color", "--no-ext-diff",
            "--", path,
        ],
        cwd=cwd,
    )
    changed: set[int] = set()
    for match in _HUNK_RE.finditer(diff):
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        changed.update(range(start, start + count))
    return changed


def _staged_blobs(paths: list[str], cwd: str) -> Iterable[tuple[str, str]]:
    if not paths:
        return
    # Lowercase -z delimits requests only. Responses use byte lengths and LF.
    proc = subprocess.run(
        ["git", "cat-file", "--batch", "-z"],
        input=b"".join(f":{path}\0".encode() for path in paths),
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors="replace").strip() or "git cat-file failed")
    stream = io.BytesIO(proc.stdout)
    for path in paths:
        header = re.fullmatch(rb"(?:[a-f0-9]{40}|[a-f0-9]{64}) blob ([0-9]{1,19})\n", stream.readline())
        if not header:
            raise RuntimeError(f"missing or invalid staged blob for {path}")
        size = int(header[1])
        if size >= len(proc.stdout) - stream.tell():
            raise RuntimeError(f"truncated staged blob for {path}")
        data = stream.read(size)
        if stream.read(1) != b"\n":
            raise RuntimeError(f"invalid staged blob delimiter for {path}")
        yield path, data.decode(errors="replace")
    if stream.read(1):
        raise RuntimeError("unexpected data after staged blobs")


def scan_staged(cwd: str | None = None) -> list[Violation]:
    root = _git(["rev-parse", "--show-toplevel"], cwd=cwd).strip()
    violations: list[Violation] = []
    paths = [path for path in staged_paths(cwd=root) if not is_excluded(path)]
    for path, blob in _staged_blobs(paths, root):
        if "\0" in blob:
            continue
        changed = staged_changed_lines(path, cwd=root)
        for violation in scan_text(blob, path):
            if changed is None:
                violations.append(violation)
                continue
            end = getattr(violation, "end_line", None) or violation.line
            if any(line in changed for line in range(violation.line, end + 1)):
                violations.append(violation)
    return violations


def format_violations(violations: list[Violation]) -> str:
    if not violations:
        return ""
    lines = [
        "ERROR: Lenovo persistence/background-command guard blocked staged changes:"
    ]
    for item in violations:
        lines.append(f"  {item.path}:{item.line}: {item.reason}")
    lines.append(
        "Remove the prohibited persistence/restart mechanism; restart workers only "
        "manually via Stop Worker then Start Worker."
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    # The CLI contract is zero-argument: python scripts/lenovo_guard.py
    del argv
    try:
        violations = scan_staged()
    except (OSError, RuntimeError) as error:
        sys.stderr.write(f"lenovo_guard: {error}\n")
        return 2
    report = format_violations(violations)
    if report:
        sys.stdout.write(report)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
