"""Sparse anchored-line snapshots from a pinned Lenovo commit object."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git_blob_lines(checkout: Path, revision: str, path: str) -> list[str] | None:
    """Read one file's lines from the exact pinned commit object, or None."""

    try:
        proc = subprocess.run(
            ["git", "-C", str(checkout), "cat-file", "blob",
             f"{revision}:{path}"],
            capture_output=True, check=False)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def anchored_file_lines(checkout: Path, revision: str,
                        discussions: list[dict]) -> dict[str, dict[str, str]]:
    """Snapshot only referenced anchored lines from the pinned source commit.

    Each referenced path maps its referenced 1-based line numbers (as compact
    JSON keys) to their text. Missing files/lines stay absent so the
    discussion planner marks them stale instead of trusting an optional API
    ``file_lines`` payload.
    """

    referenced: dict[str, set[int]] = {}
    for discussion in discussions or []:
        if not isinstance(discussion, dict):
            continue
        for note in discussion.get("notes") or []:
            if not isinstance(note, dict):
                continue
            anchor = note.get("anchor")
            if not isinstance(anchor, dict):
                continue
            path = str(anchor.get("path") or "")
            if not path:
                continue
            wanted = referenced.setdefault(path, set())
            try:
                line = int(anchor.get("line"))
            except (TypeError, ValueError):
                continue
            if line > 0:
                wanted.add(line)
    file_lines: dict[str, dict[str, str]] = {}
    for path, wanted in referenced.items():
        lines = _git_blob_lines(checkout, revision, path)
        if lines is None:
            continue
        file_lines[path] = {
            str(number): lines[number - 1]
            for number in sorted(wanted)
            if 1 <= number <= len(lines)
        }
    return file_lines


__all__ = ["anchored_file_lines"]
