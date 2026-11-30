"""Strict unified diff hunk parser for new-side inline MR comments.

Allows commenting ONLY on existing added ('+') or context (' ') new-side lines
of the current revision. Never moves or snaps ambiguous locations.
"""

from __future__ import annotations

import re
from typing import Any

from .models import EXIT_BLOCKED, TGitlabError

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _norm_path(path: str) -> str:
    cleaned = (path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def parse_unidiff_new_lines(diff_text: str) -> dict[int, dict[str, Any]]:
    """Map 1-based new-side line numbers to {'kind': 'added'|'context', 'old_line', 'new_line'}."""
    valid: dict[int, dict[str, Any]] = {}
    if not diff_text:
        return valid

    in_hunk = False
    old_ln = 0
    new_ln = 0
    old_rem = 0
    new_rem = 0
    for raw_line in diff_text.splitlines():
        match = HUNK_HEADER_RE.match(raw_line)
        if match:
            in_hunk = True
            old_ln = int(match.group(1))
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_ln = int(match.group(3))
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            continue
        if not in_hunk:
            continue
        if raw_line.startswith("\\ No newline at end of file"):
            continue
        if raw_line.startswith("+"):
            valid[new_ln] = {"kind": "added", "old_line": None, "new_line": new_ln}
            new_ln += 1
            new_rem = max(0, new_rem - 1)
        elif raw_line.startswith("-"):
            old_ln += 1
            old_rem = max(0, old_rem - 1)
        elif raw_line.startswith(" ") or (raw_line == "" and old_rem > 0 and new_rem > 0):
            valid[new_ln] = {"kind": "context", "old_line": old_ln, "new_line": new_ln}
            old_ln += 1
            new_ln += 1
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
        else:
            # Unexpected non-hunk line ends active hunk parsing cleanly
            in_hunk = False
    return valid


def summarize_diff_item(item: dict[str, Any]) -> dict[str, Any]:
    diff_text = str(item.get("diff") or "")
    added = 0
    removed = 0
    hunks = 0
    for line in diff_text.splitlines():
        if line.startswith("@@ "):
            hunks += 1
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return {
        "old_path": item.get("old_path"),
        "new_path": item.get("new_path"),
        "new_file": bool(item.get("new_file", False)),
        "deleted_file": bool(item.get("deleted_file", False)),
        "renamed_file": bool(item.get("renamed_file", False)),
        "collapsed": bool(item.get("collapsed", False)),
        "too_large": bool(item.get("too_large", False)),
        "hunk_count": hunks,
        "added_lines": added,
        "removed_lines": removed,
    }


def resolve_new_side_position(
    *,
    diffs: list[dict[str, Any]],
    diff_refs: dict[str, Any],
    target_path: str,
    new_line: int,
    mr_url: str,
) -> dict[str, Any]:
    """Validate and build exact GitLab position for an added or context new-side line.

    Never guesses, snaps, or moves ambiguous or non-hunk line numbers.
    """
    if isinstance(new_line, bool) or not isinstance(new_line, int) or new_line < 1:
        raise TGitlabError(
            "invalid_diff_position",
            f"--new-line must be a positive integer, got {new_line!r}",
            exit_code=EXIT_BLOCKED,
        )

    want = _norm_path(target_path)
    matched_item = next((d for d in diffs if _norm_path(str(d.get("new_path") or "")) == want), None)
    if matched_item is None:
        raise TGitlabError(
            "diff_file_not_found",
            f"Path {want!r} was not found in the current MR diff",
            exit_code=EXIT_BLOCKED,
            hint="Inspect available files with `t-gitlab diff --url <mr_url>`",
            next_actions=[
                {
                    "kind": "diff",
                    "command": f"t-gitlab diff --url {mr_url}",
                    "reason": "Inspect current MR diff files and hunks",
                    "args": {"url": mr_url},
                }
            ],
        )

    if bool(matched_item.get("deleted_file")):
        raise TGitlabError(
            "diff_file_deleted",
            f"Cannot anchor new-side inline comment on deleted file {want!r}",
            exit_code=EXIT_BLOCKED,
        )

    if bool(matched_item.get("collapsed")) or bool(matched_item.get("too_large")):
        raise TGitlabError(
            "diff_file_collapsed",
            f"Diff for {want!r} is collapsed or too large on GitLab; position cannot be proven",
            exit_code=EXIT_BLOCKED,
            hint="Inspect the diff or comment as a general MR discussion instead",
        )

    valid_lines = parse_unidiff_new_lines(str(matched_item.get("diff") or ""))
    line_info = valid_lines.get(new_line)
    if line_info is None:
        sample = sorted(valid_lines.keys())[:20]
        raise TGitlabError(
            "invalid_diff_position",
            f"New-side line {new_line} in {want!r} is not an added (+) or context ( ) hunk line; refusing to move location",
            exit_code=EXIT_BLOCKED,
            hint="Choose a line directly inside a unified diff hunk (`+` or context) from `t-gitlab diff`",
            details={"path": want, "requested_new_line": new_line, "available_new_lines_sample": sample},
            next_actions=[
                {
                    "kind": "diff",
                    "command": f"t-gitlab diff --url {mr_url}",
                    "reason": "Read exact diff hunks before commenting",
                    "args": {"url": mr_url},
                }
            ],
        )

    for key in ("base_sha", "start_sha", "head_sha"):
        if not diff_refs.get(key):
            raise TGitlabError(
                "missing_diff_refs",
                f"MR diff_refs is missing {key}",
                exit_code=EXIT_BLOCKED,
            )

    position: dict[str, Any] = {
        "position_type": "text",
        "base_sha": diff_refs["base_sha"],
        "start_sha": diff_refs["start_sha"],
        "head_sha": diff_refs["head_sha"],
        "old_path": matched_item.get("old_path") or want,
        "new_path": matched_item.get("new_path") or want,
        "new_line": int(line_info["new_line"]),
    }
    if line_info["kind"] == "context":
        position["old_line"] = int(line_info["old_line"])
    return position
