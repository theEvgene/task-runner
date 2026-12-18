"""Match GitLab review notes by content, position and identity."""
from __future__ import annotations

from typing import Any

from .diff_parser import HUNK_HEADER_RE, _norm_path
from .models import valid_note_id


def _known_discussion_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_known_post_id(note_id: Any = None, discussion_id: Any = None) -> bool:
    return valid_note_id(note_id) or _known_discussion_id(discussion_id)


def _matches_known_post_id(note: dict[str, Any], note_id: Any = None, discussion_id: Any = None) -> bool:
    if valid_note_id(note_id) and note.get("id") != note_id:
        return False
    if _known_discussion_id(discussion_id) and note.get("discussion_id") != discussion_id:
        return False
    return True


def _capture_post_ids(row: dict[str, Any], source: Any) -> None:
    if not isinstance(source, dict):
        return
    if valid_note_id(source.get("note_id")):
        row["note_id"] = source["note_id"]
    if _known_discussion_id(source.get("discussion_id")):
        row["discussion_id"] = source["discussion_id"]


def _bind_known_post_id(notes: list[dict[str, Any]], row: dict[str, Any]) -> list[dict[str, Any]]:
    note_id, discussion_id = row.get("note_id"), row.get("discussion_id")
    if not _has_known_post_id(note_id, discussion_id):
        return notes
    return [note for note in notes if _matches_known_post_id(note, note_id, discussion_id)]


def _confirm_known_post_ids(row: dict[str, Any], match: dict[str, Any]) -> dict[str, Any]:
    return {
        "note_id": row["note_id"] if valid_note_id(row.get("note_id")) else match.get("id"),
        "discussion_id": row["discussion_id"] if _known_discussion_id(row.get("discussion_id")) else match.get("discussion_id"),
    }


def _note_identity_mismatch(note: dict[str, Any], *, actor: str | None = None,
                            actor_id: int | None = None, expected_sha: str | None = None) -> str | None:
    author = note.get("author")
    author_id = note.get("author_id")
    if not isinstance(author, str) or not author.strip() or not valid_note_id(author_id):
        return "author"
    if (not isinstance(actor, str) or not actor.strip() or type(actor_id) is not int or actor_id < 1):
        return "author"
    if author != actor or author_id != actor_id:
        return "author"
    pos = note.get("position")
    if not isinstance(expected_sha, str) or not expected_sha.strip():
        return "revision"
    if not isinstance(pos, dict) or str(pos.get("head_sha") or "").strip().lower() != expected_sha.strip().lower():
        return "revision"
    return None


def _content_matches(note: dict[str, Any], row: dict[str, Any]) -> bool:
    if str(note.get("body") or "") != str(row.get("body") or ""):
        return False
    pos = note.get("position")
    if bool(row.get("path")) or row.get("new_line") is not None:
        if not isinstance(pos, dict) or pos.get("new_line") != row.get("new_line"):
            return False
        if _norm_path(str(pos.get("new_path") or pos.get("old_path") or "")) != _norm_path(str(row.get("path") or "")):
            return False
    elif isinstance(pos, dict):
        return False
    return True


def _note_matches(note: dict[str, Any], row: dict[str, Any], **identity: Any) -> bool:
    if not _content_matches(note, row):
        return False
    if not valid_note_id(note.get("id")) or not _known_discussion_id(note.get("discussion_id")):
        return False
    return _note_identity_mismatch(note, **identity) is None


def _matching_notes(notes: list[dict[str, Any]], row: dict[str, Any], **identity: Any) -> list[dict[str, Any]]:
    return [note for note in notes if _note_matches(note, row, **identity)]


def _mismatch_reason(notes: list[dict[str, Any]], row: dict[str, Any], **identity: Any) -> str | None:
    reasons = [r for n in notes if _content_matches(n, row) if (r := _note_identity_mismatch(n, **identity)) is not None]
    return "author" if "author" in reasons else ("revision" if reasons else None)


def _new_side_line_text(diff_text: str, target_line: int) -> str | None:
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
