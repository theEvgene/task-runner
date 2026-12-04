"""Deterministic normalization of provider diffs for cross-provider comparison.

GitHub and GitLab both expose unified hunks, but their transports differ:
`gh pr diff` emits `diff --git`/`index`/`---`/`+++` headers while GitLab's
diffs API returns bare hunks plus `old_path`/`new_path`. Neither is compared
literally. Path identity and hunk *content* are kept, while hunk line
numbers and provider-specific headers are dropped, so a rebase that only
moves line numbers still yields the same digest. The digest is computed
locally, independently on each side, and never from the other provider.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_HUNK = re.compile(r"^@@")
_INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+")
_HEADER = re.compile(r"^(diff --git |--- |\+\+\+ |new file mode |deleted file mode |"
                     r"similarity index |rename from |rename to |old mode |new mode )")


def _strip_prefix(path: str) -> str:
    path = (path or "").strip().strip('"')
    if path == "/dev/null":
        return ""
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def split_unified(text: str) -> list[dict[str, Any]]:
    """Split one unified diff into per-file blocks (GitHub `gh pr diff`)."""
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    body: list[str] = []

    def flush() -> None:
        nonlocal current, body
        if current is not None:
            current["body"] = "\n".join(body)
            files.append(current)
        current, body = None, []

    for line in (text or "").splitlines():
        if line.startswith("diff --git "):
            flush()
            parts = line[len("diff --git "):].split(" ")
            old = _strip_prefix(parts[0]) if parts else ""
            new = _strip_prefix(parts[-1]) if len(parts) > 1 else old
            current = {"oldPath": old, "newPath": new, "body": ""}
            continue
        if current is None:
            continue
        if line.startswith("--- "):
            old = _strip_prefix(line[4:])
            if old:
                current["oldPath"] = old
            continue
        if line.startswith("+++ "):
            new = _strip_prefix(line[4:])
            if new:
                current["newPath"] = new
            continue
        body.append(line)
    flush()
    return files


def gitlab_files(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adapt GitLab diff items to the same per-file shape."""
    files: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        old = str(item.get("old_path") or "")
        new = str(item.get("new_path") or "")
        files.append({
            "oldPath": old,
            "newPath": new,
            "body": str(item.get("diff") or ""),
        })
    return files


def canonical_file(entry: dict[str, Any]) -> str:
    old = _strip_prefix(str(entry.get("oldPath") or ""))
    new = _strip_prefix(str(entry.get("newPath") or ""))
    name = new or old
    lines = [f"FILE {name}"]
    if old and new and old != new:
        lines.append(f"FROM {old}")
    for line in str(entry.get("body") or "").splitlines():
        if _INDEX.match(line) or _HEADER.match(line):
            continue
        if line.startswith("\\ No newline"):
            continue
        if _HUNK.match(line):
            lines.append("@@")
            continue
        if line.startswith(("+", "-", " ")):
            lines.append(line.rstrip())
        elif line.strip():
            # Provider preamble that is not a hunk body; content lines always
            # carry a prefix, so an unprefixed line is not patch evidence.
            continue
    return "\n".join(lines)


def normalize(files: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a stable digest and path list for one side's changed files."""
    canonical = sorted((canonical_file(item) for item in files), key=lambda text: text.split("\n", 1)[0])
    payload = "\n\n".join(canonical).encode("utf-8")
    paths = sorted({text.split("\n", 1)[0][len("FILE "):] for text in canonical})
    return {
        "digest": hashlib.sha256(payload).hexdigest() if canonical else None,
        "fileCount": len(canonical),
        "paths": paths,
        "empty": not canonical,
    }
