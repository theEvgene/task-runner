"""Subprocess execution boundary: argv only, JSON in, bounded diagnostics out."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from .errors import EXIT_INVALID, TGitError

DETAIL_MAX = 400
Runner = Callable[[Sequence[str]], tuple[int, str, str]]


def default_runner(argv: Sequence[str], *, cwd: str | Path | None = None,
                   timeout: float = 900.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        [str(item) for item in argv],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def raw_default_runner(argv: Sequence[str], *, cwd: str | Path | None = None,
                       timeout: float = 900.0) -> tuple[int, bytes, bytes]:
    """The subprocess bytes unchanged.

    Text mode applies universal newlines, which rewrites CRLF to LF inside
    patch payloads and makes two different revisions compare as equal. Runners
    that must preserve significant payload bytes (``gh pr diff``) use this
    protocol instead; it is exposed as ``default_runner.raw``.
    """

    proc = subprocess.run(
        [str(item) for item in argv],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


default_runner.raw = raw_default_runner  # type: ignore[attr-defined]


def last_json_object(text: str) -> dict | None:
    """The last complete JSON object printed on a line, if any."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def run_json(runner: Runner, argv: Sequence[str], *, what: str,
             cwd: str | Path | None = None) -> dict:
    """Run one existing driver and require a JSON object on stdout.

    A non-zero exit is not silently accepted: the driver's own JSON error is
    preserved in ``details`` while t-git reports a stable refusal.
    """
    try:
        code, out, err = runner(argv)
    except (OSError, subprocess.SubprocessError) as error:
        raise TGitError(
            "driver-unavailable",
            f"{what} could not be started: {error}",
            exit_code=EXIT_INVALID,
            hint="Verify the driver path and the host Python installation.",
        ) from error
    payload = last_json_object(out)
    if payload is None:
        detail = (err or out or "").strip()[:DETAIL_MAX]
        raise TGitError(
            "driver-no-result",
            f"{what} returned no JSON result (exit {code})",
            exit_code=EXIT_INVALID,
            details={"exit": code, "detail": detail},
        )
    if code != 0:
        raise TGitError(
            "driver-refused",
            f"{what} refused (exit {code})",
            exit_code=code if code in (1, 2, 3, 4, 6) else EXIT_INVALID,
            hint=str(payload.get("nextAction") or payload.get("reason") or "").strip() or None,
            details={"exit": code, "result": payload},
        )
    return payload


def git(runner: Runner, args: Sequence[str], worktree: str | Path) -> str:
    """Run one read-only git command and return stripped stdout."""
    code, out, err = runner(["git", *args])
    if code != 0:
        raise TGitError(
            "git-refused",
            f"git {' '.join(args)} failed in {worktree}",
            exit_code=1,
            details={"exit": code, "detail": (err or out).strip()[:DETAIL_MAX]},
        )
    return out.strip()
