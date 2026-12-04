"""Deterministic normalization of provider diffs for cross-provider comparison.

GitHub and GitLab both expose unified hunks, but their transports differ:
`gh pr diff` emits `diff --git`/`index`/`---`/`+++` headers while GitLab's
diffs API returns bare hunks plus `old_path`/`new_path`. Neither is compared
literally. Path identity, changed payload bytes (including trailing spaces and
line endings), file mode, new/deleted/rename and missing-final-newline
markers are kept, while hunk line numbers and provider-specific headers are
dropped, so a rebase that only moves line numbers still yields the same
digest. The digest is computed locally, independently on each side, and never
from the other provider.

GitLab may split one file's diff across several `chunked_part` records when a
response is oversized. Those parts are reassembled before normalization, and
an incomplete part set is reported so the caller can treat the evidence as
unavailable instead of comparing a fragment.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_HUNK = re.compile(r"^@@")
_INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+(?: ([0-7]{6}))?$")
_MODE = re.compile(r"^[0-7]{6}$")


def _strip_prefix(path: str) -> str:
    path = (path or "").strip().strip('"')
    if path == "/dev/null":
        return ""
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _lines(text: str) -> list[str]:
    """Split on LF only, preserving CR and trailing spaces as payload bytes."""
    value = text or ""
    rows = value.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    return rows


def _mode(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or text in ("0", "000000") or not _MODE.fullmatch(text):
        return None
    return text


def _entry(old: str, new: str) -> dict[str, Any]:
    return {"oldPath": old, "newPath": new, "body": "",
            "oldMode": None, "newMode": None, "newFile": False,
            "deletedFile": False, "renamedFile": False, "binary": False,
            "problem": None}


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

    for line in _lines(text):
        if line.startswith("diff --git "):
            flush()
            parts = line[len("diff --git "):].split(" ")
            old = _strip_prefix(parts[0]) if parts else ""
            new = _strip_prefix(parts[-1]) if len(parts) > 1 else old
            current = _entry(old, new)
            continue
        if current is None:
            continue
        if line.startswith("new file mode "):
            current["newFile"] = True
            current["newMode"] = _mode(line.split()[-1])
            continue
        if line.startswith("deleted file mode "):
            current["deletedFile"] = True
            current["oldMode"] = _mode(line.split()[-1])
            continue
        if line.startswith("old mode "):
            current["oldMode"] = _mode(line.split()[-1])
            continue
        if line.startswith("new mode "):
            current["newMode"] = _mode(line.split()[-1])
            continue
        if line.startswith("index "):
            match = _INDEX.match(line)
            if match and match.group(1):
                current["oldMode"] = current["oldMode"] or _mode(match.group(1))
                current["newMode"] = current["newMode"] or _mode(match.group(1))
            continue
        if line.startswith("rename from ") or line.startswith("rename to "):
            current["renamedFile"] = True
            continue
        if line.startswith("similarity index "):
            continue
        if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current["binary"] = True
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
    """Adapt GitLab diff items, reassembling oversized per-file diff parts."""
    order: list[tuple[str, str]] = []
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        old = str(item.get("old_path") or "")
        new = str(item.get("new_path") or "")
        key = (old, new)
        entry = grouped.get(key)
        if entry is None:
            entry = _entry(old, new)
            entry["parts"] = {}
            entry["partTotal"] = 0
            entry["whole"] = None
            grouped[key] = entry
            order.append(key)
        for flag, name in (("new_file", "newFile"), ("deleted_file", "deletedFile"),
                           ("renamed_file", "renamedFile"),
                           ("binary", "binary")):
            if item.get(flag):
                entry[name] = True
        if item.get("old_path") and item.get("new_path") \
                and str(item["old_path"]) != str(item["new_path"]):
            entry["renamedFile"] = True
        if _mode(item.get("a_mode")):
            entry["oldMode"] = entry["oldMode"] or _mode(item.get("a_mode"))
        if _mode(item.get("b_mode")):
            entry["newMode"] = entry["newMode"] or _mode(item.get("b_mode"))
        text = str(item.get("diff") or "")
        part = item.get("chunked_part")
        if part is not None and not item.get("positions_part"):
            try:
                index = int(part)
                total = int(item.get("chunked_total_parts") or 0)
            except (TypeError, ValueError):
                entry["problem"] = "chunked-part-malformed"
                continue
            entry["parts"][index] = text
            entry["partTotal"] = max(entry["partTotal"], total)
        elif text:
            entry["whole"] = text
    files: list[dict[str, Any]] = []
    for key in order:
        entry = grouped[key]
        body = ""
        if entry["parts"]:
            total = entry["partTotal"]
            if total <= 0 or sorted(entry["parts"]) != list(range(1, total + 1)):
                entry["problem"] = entry["problem"] or "chunked-part-incomplete"
            else:
                body = "".join(entry["parts"][index]
                               for index in range(1, total + 1))
        elif entry["whole"] is not None:
            body = entry["whole"]
        entry["body"] = body
        files.append(entry)
    return files


def canonical_file(entry: dict[str, Any]) -> str:
    old = _strip_prefix(str(entry.get("oldPath") or ""))
    new = _strip_prefix(str(entry.get("newPath") or ""))
    name = new or old
    lines = [f"FILE {name}"]
    if old and new and old != new:
        lines.append(f"FROM {old}")
    if entry.get("newFile"):
        lines.append(("NEWFILE " + (entry.get("newMode") or "")).rstrip())
    elif entry.get("deletedFile"):
        lines.append(("DELETEDFILE " + (entry.get("oldMode") or "")).rstrip())
    elif entry.get("renamedFile") or (old and new and old != new):
        lines.append("RENAMED")
    if not entry.get("newFile") and not entry.get("deletedFile"):
        old_mode = _mode(entry.get("oldMode"))
        new_mode = _mode(entry.get("newMode"))
        if old_mode or new_mode:
            lines.append(f"MODE {old_mode or '-'} {new_mode or '-'}")
    if entry.get("binary"):
        lines.append("BINARY")
    for line in _lines(str(entry.get("body") or "")):
        if _INDEX.match(line):
            continue
        if line.startswith((
                "diff --git ", "--- ", "+++ ", "new file mode ",
                "deleted file mode ", "similarity index ", "rename from ",
                "rename to ", "old mode ", "new mode ")):
            continue
        if line.startswith("\\ No newline"):
            # Keep the marker where it appeared: its position says which side
            # (old or new) is missing the final newline.
            lines.append("NO_NEWLINE")
            continue
        if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            continue
        if _HUNK.match(line):
            lines.append("@@")
            continue
        if line.startswith(("+", "-", " ")):
            # Payload bytes are significant, including trailing spaces and CR.
            lines.append(line)
        elif line.strip():
            # Provider preamble that is not a hunk body; content lines always
            # carry a prefix, so an unprefixed line is not patch evidence.
            continue
    return "\n".join(lines)


def normalize(files: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a stable digest and path list for one side's changed files."""
    problems = [str(item.get("newPath") or item.get("oldPath") or "unknown")
                for item in files if item.get("problem")]
    canonical = sorted((canonical_file(item) for item in files),
                       key=lambda text: text.split("\n", 1)[0])
    payload = "\n\n".join(canonical).encode("utf-8")
    paths = sorted({text.split("\n", 1)[0][len("FILE "):] for text in canonical})
    return {
        "digest": hashlib.sha256(payload).hexdigest() if canonical else None,
        "fileCount": len(canonical),
        "paths": paths,
        "empty": not canonical,
        "problems": problems,
    }
