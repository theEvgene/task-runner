"""Read exact changed paths, including both endpoints of Git renames."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def _records(output: bytes) -> list[str]:
    if not output:
        return []
    if not output.endswith(b"\0"):
        raise ValueError("Git path output must be NUL-terminated")
    return [os.fsdecode(item) for item in output[:-1].split(b"\0")]


def _diff_paths(output: bytes) -> list[str]:
    records = _records(output)
    paths: list[str] = []
    offset = 0
    while offset < len(records):
        status = records[offset]
        count = 2 if status.startswith(("R", "C")) else 1
        if not status or offset + count >= len(records):
            raise ValueError("Incomplete Git name-status record")
        paths.extend(records[offset + 1:offset + 1 + count])
        offset += 1 + count
    return list(dict.fromkeys(paths))


def _status_paths(output: bytes) -> list[str]:
    records = _records(output)
    paths: list[str] = []
    offset = 0
    while offset < len(records):
        record = records[offset]
        if len(record) < 4 or record[2] != " ":
            raise ValueError("Incomplete Git porcelain record")
        destination = record[3:]
        if "R" in record[:2] or "C" in record[:2]:
            if offset + 1 >= len(records):
                raise ValueError("Missing Git rename source")
            # Porcelain -z emits destination followed by the original path.
            offset += 1
            paths.append(records[offset])
        paths.append(destination)
        offset += 1
    return list(dict.fromkeys(paths))


def changed_diff(root: Path, *, base: str | None = None, head: str | None = None,
                 paths: list[str] | None = None) -> str:
    """Return a unified=0 diff for changed paths (base/head or working tree vs HEAD)."""
    if bool(base) != bool(head):
        raise ValueError("--base and --head must be supplied together")
    prefix = ["git", "-C", str(root)]
    if base and head:
        argv = [*prefix, "diff", "--unified=0", "--no-ext-diff", base, head, "--"]
    else:
        argv = [*prefix, "diff", "--unified=0", "--no-ext-diff", "HEAD", "--"]
    if paths:
        argv.extend(paths)
    try:
        return subprocess.check_output(argv, stderr=subprocess.DEVNULL).decode("utf-8", "replace")
    except (subprocess.CalledProcessError, OSError):
        return ""


def changed_files(root: Path, base: str | None = None,
                  head: str | None = None) -> list[str]:
    if bool(base) != bool(head):
        raise ValueError("--base and --head must be supplied together")
    prefix = ["git", "-C", str(root)]
    if base and head:
        output = subprocess.check_output([
            *prefix, "diff", "--name-status", "-z", "--no-ext-diff",
            "--find-renames", base, head, "--",
        ])
        return _diff_paths(output)
    output = subprocess.check_output([
        *prefix, "status", "--porcelain=v1", "-z", "--untracked-files=all",
    ])
    return _status_paths(output)
