"""Strict unified diff hunk parser for new-side inline MR comments.

Allows commenting ONLY on existing added ('+') or context (' ') new-side lines
of the current revision. Never moves or snaps ambiguous locations.
"""

from __future__ import annotations

import re
from typing import Any

from .models import EXIT_BLOCKED, EXIT_INVALID, TGitlabError, parse_mr_url, validate_sha

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ALLOWED_POSITION_KEYS = frozenset(
    {
        "mr_url",
        "position_type",
        "base_sha",
        "start_sha",
        "head_sha",
        "old_path",
        "new_path",
        "new_line",
        "old_line",
    }
)


def _norm_path(path: str) -> str:
    cleaned = (path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _validate_rel_path(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TGitlabError("invalid_position_payload", f"{label} must be a non-empty path string", exit_code=EXIT_INVALID)
    cleaned = raw.strip()
    normed = _norm_path(cleaned)
    if not normed or ".." in normed.split("/"):
        raise TGitlabError("invalid_position_payload", f"{label} is not a valid diff path: {raw!r}", exit_code=EXIT_INVALID)
    return cleaned


def _validate_pos_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise TGitlabError("invalid_position_payload", f"{label} must be a positive integer", exit_code=EXIT_INVALID)
    return raw


def _diff_next_action(mr_url: str, reason: str = "Inspect current MR diff files and hunks") -> list[dict[str, Any]]:
    return [
        {
            "kind": "diff",
            "command": f"t-gitlab diff --url {mr_url}",
            "reason": reason,
            "args": {"url": mr_url},
        }
    ]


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
            in_hunk = False
    return valid


def new_side_line_text(diff_text: str, target_line: int) -> str | None:
    """Return exact text of one added/context new-side line from a unified diff."""
    if isinstance(target_line, bool) or not isinstance(target_line, int) or target_line < 1:
        return None
    in_hunk = False
    old_ln = new_ln = old_rem = new_rem = 0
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
            if new_ln == target_line:
                return raw_line[1:]
            new_ln += 1
            new_rem = max(0, new_rem - 1)
        elif raw_line.startswith("-"):
            old_ln += 1
            old_rem = max(0, old_rem - 1)
        elif raw_line.startswith(" ") or (raw_line == "" and old_rem > 0 and new_rem > 0):
            if new_ln == target_line:
                return raw_line[1:] if raw_line.startswith(" ") else ""
            old_ln += 1
            new_ln += 1
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
        else:
            in_hunk = False
    return None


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


def parse_inline_position_input(raw_position: Any, *, mr_url: str | None = None) -> dict[str, Any]:
    """Parse and validate a ready-made inline position JSON object offline."""
    import json

    if isinstance(raw_position, str):
        text = raw_position.strip()
        if not text:
            raise TGitlabError("invalid_position_payload", "Inline position payload is empty", exit_code=EXIT_INVALID)
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TGitlabError("invalid_position_payload", f"Malformed inline position JSON: {exc}", exit_code=EXIT_INVALID) from exc
    elif isinstance(raw_position, dict):
        obj = dict(raw_position)
    else:
        raise TGitlabError("invalid_position_payload", "Inline position must be a JSON object", exit_code=EXIT_INVALID)

    if not isinstance(obj, dict):
        raise TGitlabError("invalid_position_payload", "Inline position must be a JSON object", exit_code=EXIT_INVALID)

    unknown = sorted(set(obj.keys()) - _ALLOWED_POSITION_KEYS)
    if unknown:
        raise TGitlabError(
            "invalid_position_payload",
            f"Unsupported inline position fields: {', '.join(unknown)}",
            exit_code=EXIT_INVALID,
        )

    if obj.get("position_type") != "text":
        raise TGitlabError(
            "invalid_position_payload",
            f"position_type must be 'text', got {obj.get('position_type')!r}",
            exit_code=EXIT_INVALID,
        )

    pos_mr_url: str | None = None
    if obj.get("mr_url") is not None:
        if not isinstance(obj["mr_url"], str):
            raise TGitlabError("invalid_position_payload", "position.mr_url must be a string", exit_code=EXIT_INVALID)
        pos_mr_url = parse_mr_url(obj["mr_url"])["url"]
        if mr_url:
            want_mr = parse_mr_url(mr_url)["url"]
            if pos_mr_url != want_mr:
                raise TGitlabError(
                    "position_mr_mismatch",
                    f"Inline position belongs to {pos_mr_url}, expected {want_mr}",
                    exit_code=EXIT_INVALID,
                    details={"position_mr_url": pos_mr_url, "expected_mr_url": want_mr},
                    next_actions=_diff_next_action(want_mr, "Fetch diff and ready positions for the requested MR"),
                )

    base_sha = validate_sha(str(obj.get("base_sha") or ""), "position.base_sha")
    start_sha = validate_sha(str(obj.get("start_sha") or ""), "position.start_sha")
    head_sha = validate_sha(str(obj.get("head_sha") or ""), "position.head_sha")
    old_path = _validate_rel_path(obj.get("old_path"), "position.old_path")
    new_path = _validate_rel_path(obj.get("new_path"), "position.new_path")
    new_line = _validate_pos_int(obj.get("new_line"), "position.new_line")

    normalized: dict[str, Any] = {
        "position_type": "text",
        "base_sha": base_sha,
        "start_sha": start_sha,
        "head_sha": head_sha,
        "old_path": old_path,
        "new_path": new_path,
        "new_line": new_line,
    }
    if pos_mr_url is not None:
        normalized["mr_url"] = pos_mr_url
    if "old_line" in obj and obj["old_line"] is not None:
        normalized["old_line"] = _validate_pos_int(obj["old_line"], "position.old_line")
    return normalized


def build_inline_positions(
    item: dict[str, Any],
    *,
    diff_refs: dict[str, Any],
    mr_url: str,
) -> list[dict[str, Any]]:
    """Build compact, reusable ready-made position dicts for commentable lines of a diff item."""
    if bool(item.get("deleted_file")) or bool(item.get("collapsed")) or bool(item.get("too_large")):
        return []
    base_sha = str(diff_refs.get("base_sha") or "").lower()
    start_sha = str(diff_refs.get("start_sha") or "").lower()
    head_sha = str(diff_refs.get("head_sha") or "").lower()
    if not (base_sha and start_sha and head_sha):
        return []
    new_path = str(item.get("new_path") or "")
    old_path = str(item.get("old_path") or new_path)
    if not new_path:
        return []

    valid_lines = parse_unidiff_new_lines(str(item.get("diff") or ""))
    positions: list[dict[str, Any]] = []
    for ln in sorted(valid_lines):
        info = valid_lines[ln]
        entry: dict[str, Any] = {
            "mr_url": mr_url,
            "position_type": "text",
            "base_sha": base_sha,
            "start_sha": start_sha,
            "head_sha": head_sha,
            "old_path": old_path,
            "new_path": new_path,
            "new_line": int(info["new_line"]),
        }
        if info["kind"] == "context":
            entry["old_line"] = int(info["old_line"])
        positions.append(entry)
    return positions


def _lookup_diff_item_checked(diffs: list[dict[str, Any]], target_path: str, mr_url: str) -> dict[str, Any]:
    want = _norm_path(target_path)
    matched_item = next((d for d in diffs if _norm_path(str(d.get("new_path") or "")) == want), None)
    if matched_item is None:
        raise TGitlabError(
            "diff_file_not_found",
            f"Path {want!r} was not found in the current MR diff",
            exit_code=EXIT_BLOCKED,
            hint="Inspect available files with `t-gitlab diff --url <mr_url>`",
            next_actions=_diff_next_action(mr_url),
        )
    if bool(matched_item.get("deleted_file")):
        raise TGitlabError(
            "diff_file_deleted",
            f"Cannot anchor new-side inline comment on deleted file {want!r}",
            exit_code=EXIT_BLOCKED,
            next_actions=_diff_next_action(mr_url),
        )
    if bool(matched_item.get("collapsed")) or bool(matched_item.get("too_large")):
        raise TGitlabError(
            "diff_file_collapsed",
            f"Diff for {want!r} is collapsed or too large on GitLab; position cannot be proven",
            exit_code=EXIT_BLOCKED,
            hint="Inspect the diff or comment as a general MR discussion instead",
        )
    return matched_item


def _require_diff_refs(diff_refs: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in ("base_sha", "start_sha", "head_sha"):
        val = str(diff_refs.get(key) or "").lower()
        if not val:
            raise TGitlabError("missing_diff_refs", f"MR diff_refs is missing {key}", exit_code=EXIT_BLOCKED)
        out[key] = val
    return out


def resolve_new_side_position(
    *,
    diffs: list[dict[str, Any]],
    diff_refs: dict[str, Any],
    target_path: str,
    new_line: int,
    mr_url: str,
) -> dict[str, Any]:
    """Validate and build exact GitLab position for an added or context new-side line."""
    if isinstance(new_line, bool) or not isinstance(new_line, int) or new_line < 1:
        raise TGitlabError(
            "invalid_diff_position",
            f"--new-line must be a positive integer, got {new_line!r}",
            exit_code=EXIT_BLOCKED,
        )

    want = _norm_path(target_path)
    matched_item = _lookup_diff_item_checked(diffs, want, mr_url)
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
            next_actions=_diff_next_action(mr_url, "Read exact diff hunks before commenting"),
        )

    refs = _require_diff_refs(diff_refs)
    position: dict[str, Any] = {
        "position_type": "text",
        "base_sha": refs["base_sha"],
        "start_sha": refs["start_sha"],
        "head_sha": refs["head_sha"],
        "old_path": matched_item.get("old_path") or want,
        "new_path": matched_item.get("new_path") or want,
        "new_line": int(line_info["new_line"]),
    }
    if line_info["kind"] == "context":
        position["old_line"] = int(line_info["old_line"])
    return position


def validate_ready_position(
    *,
    diffs: list[dict[str, Any]],
    diff_refs: dict[str, Any],
    ready_position: dict[str, Any],
    mr_url: str,
) -> dict[str, Any]:
    """Validate a ready-made inline position against current MR refs and diff hunks."""
    parsed = parse_inline_position_input(ready_position, mr_url=mr_url)
    refs = _require_diff_refs(diff_refs)

    for key in ("base_sha", "start_sha", "head_sha"):
        if parsed[key] != refs[key]:
            raise TGitlabError(
                "sha_mismatch",
                f"Inline position {key} is stale: expected {parsed[key]}, observed {refs[key]}",
                exit_code=EXIT_BLOCKED,
                details={
                    "ref": key,
                    "expected_sha": parsed["head_sha"],
                    "observed_sha": refs["head_sha"],
                    "expected_diff_refs": {k: parsed[k] for k in ("base_sha", "start_sha", "head_sha")},
                    "observed_diff_refs": refs,
                },
                next_actions=_diff_next_action(mr_url, "Fetch updated diff and fresh ready positions"),
            )

    matched_item = _lookup_diff_item_checked(diffs, parsed["new_path"], mr_url)
    actual_old_path = str(matched_item.get("old_path") or matched_item.get("new_path") or "")
    actual_new_path = str(matched_item.get("new_path") or "")
    if _norm_path(actual_old_path) != _norm_path(parsed["old_path"]):
        raise TGitlabError(
            "invalid_diff_position",
            f"Inline position old_path {parsed['old_path']!r} != current diff old_path {actual_old_path!r}",
            exit_code=EXIT_BLOCKED,
            details={"expected_old_path": actual_old_path, "provided_old_path": parsed["old_path"]},
            next_actions=_diff_next_action(mr_url, "Read updated diff positions"),
        )

    valid_lines = parse_unidiff_new_lines(str(matched_item.get("diff") or ""))
    new_line = int(parsed["new_line"])
    line_info = valid_lines.get(new_line)
    if line_info is None:
        sample = sorted(valid_lines.keys())[:20]
        raise TGitlabError(
            "invalid_diff_position",
            f"Inline position new_line {new_line} in {actual_new_path!r} is not an added (+) or context ( ) hunk line",
            exit_code=EXIT_BLOCKED,
            details={"path": actual_new_path, "requested_new_line": new_line, "available_new_lines_sample": sample},
            next_actions=_diff_next_action(mr_url, "Read exact diff hunks before commenting"),
        )

    provided_old_line = parsed.get("old_line")
    if line_info["kind"] == "added":
        if provided_old_line is not None:
            raise TGitlabError(
                "invalid_diff_position",
                f"Added (+) line {new_line} in {actual_new_path!r} must not include old_line={provided_old_line}; refusing ambiguous position",
                exit_code=EXIT_BLOCKED,
                next_actions=_diff_next_action(mr_url, "Use exact ready position from diff"),
            )
    elif provided_old_line != int(line_info["old_line"]):
        raise TGitlabError(
            "invalid_diff_position",
            f"Context ( ) line {new_line} in {actual_new_path!r} requires old_line={line_info['old_line']}, got {provided_old_line!r}",
            exit_code=EXIT_BLOCKED,
            details={"expected_old_line": line_info["old_line"], "provided_old_line": provided_old_line, "new_line": new_line},
            next_actions=_diff_next_action(mr_url, "Use exact ready position from diff"),
        )

    gitlab_pos: dict[str, Any] = {
        "position_type": "text",
        "base_sha": refs["base_sha"],
        "start_sha": refs["start_sha"],
        "head_sha": refs["head_sha"],
        "old_path": actual_old_path,
        "new_path": actual_new_path,
        "new_line": int(line_info["new_line"]),
    }
    if line_info["kind"] == "context":
        gitlab_pos["old_line"] = int(line_info["old_line"])
    return gitlab_pos
