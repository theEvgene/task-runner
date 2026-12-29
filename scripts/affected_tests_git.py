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


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip()
                         or f"Git {args[0]} failed")
    return result.stdout


def _commit(root: Path, ref: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.warnAmbiguousRefs=true",
         "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
        capture_output=True,
    )
    if result.returncode or result.stderr:
        raise ValueError(f"Missing or ambiguous Git revision: {ref}")
    return result.stdout.decode("ascii").strip()


def _range(root: Path, base: str | None, head: str | None) -> tuple[str, str]:
    if base is None and head is None:
        tip = _commit(root, "HEAD")
        upstream = _commit(root, "refs/remotes/origin/main")
        bases = _git(root, "merge-base", "--all", upstream, tip).decode().splitlines()
        if len(bases) != 1:
            raise ValueError("Expected one merge base with origin/main")
        return bases[0], tip
    if not base or not head:
        raise ValueError("--base and --head must be supplied together")
    return _commit(root, base), _commit(root, head)


def changed_diff(root: Path, *, base: str | None = None, head: str | None = None,
                 paths: list[str] | None = None) -> str:
    """Keep edits in separate patches so a later revert cannot mask a deletion."""
    try:
        start, tip = _range(root, base, head)
        if head is not None and tip != _commit(root, "HEAD"):
            return ""
        scope = ["--", *(paths or [])]
        if _git(root, "--literal-pathspecs", "ls-files", "--others",
                "--exclude-standard", "-z", *scope):
            return ""
        patches = [
            _git(root, "--literal-pathspecs", "diff", "--unified=1", "--no-color",
                 "--no-ext-diff", "--no-textconv", *revs, *scope)
            for revs in ((start, tip), ("--cached", "HEAD"), ())
        ]
        return b"".join(patches).decode("utf-8", "replace")
    except (ValueError, OSError):
        # Explicit --files can run outside Git. Never narrow without evidence.
        return ""


def changed_files(root: Path, base: str | None = None,
                  head: str | None = None) -> list[str]:
    start, tip = _range(root, base, head)
    committed = _git(root, "diff", "--name-status", "-z", "--no-ext-diff",
                     "--find-renames", start, tip, "--")
    dirty = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    return list(dict.fromkeys(_diff_paths(committed) + _status_paths(dirty)))
