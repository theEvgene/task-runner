"""UTF-8 safety helpers for the GitLab -> signed queue -> GitHub mirror.

The mirror pipeline carries titles, descriptions, and discussion bodies that
can contain Cyrillic, Markdown, quotes, and newlines.  Windows child Python
processes otherwise inherit the console code page (cp1251/cp866/cp1252) and
emit bytes the Dell reader would turn into U+FFFD under ``errors="replace"``.
Everything here makes the pipeline strict UTF-8 end to end and fails closed on
encoding damage instead of silently rewriting user text.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPLACEMENT = "\ufffd"


def configure_stdio() -> None:
    """Force this entrypoint's stdout/stderr to strict UTF-8.

    Safe to call repeatedly and harmless when a stream is already UTF-8.
    A redirected stream (tests, queue worker capture) is reconfigured too so
    the child always emits UTF-8 regardless of the parent's locale.
    """

    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="strict")
            except (OSError, ValueError):
                pass


def utf8_env(base: dict | None = None) -> dict:
    """Copy an environment and force UTF-8 Python I/O for every child."""

    env = dict(os.environ if base is None else base)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_utf8(command: list, *, cwd: Path | None = None,
             env: dict | None = None,
             input_text: str | None = None) -> subprocess.CompletedProcess:
    """Run a child command with strict UTF-8 decoding (never ``replace``)."""

    return subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd) if cwd else None,
        env=utf8_env(env),
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
    )


def contains_replacement(value: object) -> bool:
    """True when any string in a nested JSON-like value has U+FFFD."""

    if isinstance(value, str):
        return REPLACEMENT in value
    if isinstance(value, dict):
        return any(contains_replacement(key) or contains_replacement(item)
                   for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_replacement(item) for item in value)
    return False


def guard_text(value: object, label: str = "payload") -> None:
    """Raise ``ValueError`` when replacement corruption reached the payload."""

    if contains_replacement(value):
        raise ValueError(
            f"{label} contains U+FFFD replacement corruption; refusing to mirror")


def json_text(data: object) -> str:
    """Compact JSON with literal UTF-8 (no ASCII escaping of Cyrillic)."""

    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def read_json(path: Path) -> dict:
    """Read one strict UTF-8 JSON object."""

    text = Path(path).read_text(encoding="utf-8", errors="strict")
    guard_text(text, str(path))
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data

__all__ = ["configure_stdio", "utf8_env", "run_utf8", "contains_replacement",
           "guard_text", "json_text", "read_json", "REPLACEMENT"]
