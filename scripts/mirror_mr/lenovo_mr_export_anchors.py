"""Sparse anchored-line snapshots from a pinned Lenovo commit object."""

from __future__ import annotations

import codecs
import subprocess
from typing import BinaryIO
from pathlib import Path


def _sparse_blob(stream: BinaryIO, size: int, wanted: set[int] | None):
    """Validate all UTF-8 while retaining only requested lines."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    result = {}
    number = 1
    parts = []
    while size:
        chunk = stream.read(min(size, 65536))
        if not chunk:
            raise EOFError
        size -= len(chunk)
        if wanted is None:
            continue
        try:
            text = decoder.decode(chunk, final=not size)
        except UnicodeDecodeError:
            wanted = None
            continue
        segments = text.split("\n")
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            if number in wanted:
                if segment:
                    parts.append(segment)
                if not last or (not size and parts):
                    result[str(number)] = "".join(parts).removesuffix("\r")
                    parts.clear()
            if not last:
                number += 1
    if stream.read(1) != b"\n":
        raise EOFError
    return result if wanted is not None else None


def _batch_lines(checkout: Path, revision: str, referenced: dict[str, set[int]]):
    result = {}
    if not referenced:
        return result
    try:
        # -z accepts embedded newlines even on Git versions predating -Z.
        # Alternate requests and responses so neither pipe can fill up.
        with subprocess.Popen(
            ["git", "-C", str(checkout), "cat-file", "--batch", "-z"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as proc:
            for path, wanted in referenced.items():
                request = f"{revision}:{path}".encode("utf-8")
                if b"\0" in request:
                    continue
                proc.stdin.write(request + b"\0")
                proc.stdin.flush()
                header = proc.stdout.readline()
                # Missing responses echo the entire request, including newlines.
                missing = request + b" missing\n"
                if header and missing.startswith(header):
                    tail = missing[len(header):]
                    if proc.stdout.read(len(tail)) != tail:
                        break
                    continue
                fields = header.split()
                if len(fields) != 3 or not fields[2].isdigit():
                    break
                lines = _sparse_blob(proc.stdout, int(fields[2]),
                                     wanted if fields[1] == b"blob" else None)
                if lines is not None:
                    result[path] = lines
    except (OSError, EOFError):
        pass
    return result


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
    return _batch_lines(checkout, revision, referenced)


__all__ = ["anchored_file_lines"]
