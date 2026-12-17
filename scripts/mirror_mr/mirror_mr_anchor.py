"""Pure discussion anchor normalisation and outdated-state helpers."""

from __future__ import annotations

import hashlib

_MISSING = object()


def content_hash(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def normalise_gitlab_discussions(raw: list) -> list:
    """Normalise GitLab discussion records into a stable read-only shape.

    System notes are skipped.  Each kept note carries its original body and
    optional diff anchor; closed/resolved state is captured per discussion.
    """

    result = []
    if not isinstance(raw, list):
        return result
    for index, discussion in enumerate(raw):
        if not isinstance(discussion, dict):
            continue
        discussion_id = str(discussion.get("id")
                            or discussion.get("discussion_id")
                            or f"discussion-{index + 1}")
        notes = []
        raw_notes = discussion.get("notes")
        if not isinstance(raw_notes, list):
            raw_notes = [discussion] if discussion.get("body") is not None else []
        resolvable = [note for note in raw_notes
                      if isinstance(note, dict) and bool(note.get("resolvable"))]
        closed = bool(
            discussion.get("resolved") or discussion.get("closed")
            or discussion.get("is_resolved")
            or str(discussion.get("state") or "").lower()
            in ("resolved", "closed")
            or (bool(resolvable)
                and all(note.get("resolved") is True for note in resolvable)))
        for note in raw_notes:
            if not isinstance(note, dict) or note.get("system") is True:
                continue
            try:
                note_id = int(note.get("id") or note.get("note_id"))
            except (TypeError, ValueError):
                continue
            body = str(note.get("body") if note.get("body") is not None else "")
            position = note.get("position") if isinstance(note.get("position"), dict) else {}
            new_line_raw = position.get("new_line")
            old_line_raw = position.get("old_line")
            old_only = old_line_raw is not None and new_line_raw is None
            old_path = str(position.get("old_path") or "")
            head_sha = str(position.get("head_sha") or "").strip().lower()
            if old_only:
                # A deleted line exists only on the LEFT side. Never let its
                # numeric old_line fall through to a RIGHT-side replacement
                # line at the same number when the new side has no such line.
                path = str(old_path or position.get("new_path")
                           or note.get("path") or "")
                line_raw = old_line_raw
                side = "LEFT"
                post_path = old_path or None
            elif new_line_raw is not None:
                path = str(position.get("new_path") or old_path
                           or note.get("path") or "")
                line_raw = new_line_raw
                side = "RIGHT"
                post_path = path or None
            else:
                path = str(position.get("new_path") or old_path
                           or note.get("path") or "")
                line_raw = note.get("line")
                side = "RIGHT"
                post_path = path or None
            anchor = None
            try:
                line = int(line_raw)
            except (TypeError, ValueError):
                line = 0
            if path and line > 0:
                anchor = {"path": path, "line": line, "side": side,
                          "post_path": post_path}
                if head_sha:
                    anchor["head_sha"] = head_sha
            note_outdated = bool(note.get("outdated")
                                 or position.get("outdated")
                                 or (position.get("old_line") is not None
                                     and position.get("new_line") is None))
            note_closed = closed or bool(note.get("resolved")
                                         or note.get("closed"))
            notes.append({
                "note_id": note_id, "body": body, "anchor": anchor,
                "outdated": note_outdated, "closed": note_closed,
                "is_root": len(notes) == 0,
            })
        if notes:
            result.append({"discussion_id": discussion_id,
                           "resolved": closed, "notes": notes})
    return result


def _line_text(file_lines, path: str, line: int):
    if not isinstance(file_lines, dict):
        return _MISSING
    if path not in file_lines:
        return _MISSING
    lines = file_lines[path]
    if isinstance(lines, dict):
        for key in (str(line), line):
            if key in lines:
                return str(lines[key])
        return _MISSING
    if isinstance(lines, list):
        if 1 <= line <= len(lines):
            return str(lines[line - 1])
        return _MISSING
    return _MISSING


def _make_anchor(source_anchor: dict | None, file_lines,
                 source_revision: str = "") -> tuple[dict | None, bool]:
    if not source_anchor:
        return None, False
    path = str(source_anchor["path"])
    side = str(source_anchor.get("side") or "RIGHT").upper()
    if side not in ("LEFT", "RIGHT"):
        side = "RIGHT"
    if side == "LEFT":
        raw_post = source_anchor.get("post_path", path)
        post_path = str(raw_post) if raw_post else None
    else:
        post_path = path or None
    raw_head = str(source_anchor.get("head_sha") or "").strip().lower()
    head_sha = raw_head or str(source_revision or "")
    anchor = {"path": path,
              "line": int(source_anchor["line"]),
              "side": side,
              "post_path": post_path,
              "original_path": path,
              "original_line": int(source_anchor["line"]),
              "line_hash": None,
              "commit_sha": head_sha}
    if raw_head:
        anchor["head_sha"] = raw_head
    if side == "LEFT":
        # The old-side line belongs to the base revision, not source_revision.
        return anchor, False
    current = str(source_revision or "").strip().lower()
    if raw_head and current and raw_head != current:
        # The line belongs to the older position head.  The snapshot only
        # proves the newer revision's line, so do not attach it inline to a
        # possible replacement line; keep the old position explicitly stale.
        anchor["post_path"] = None
        return anchor, True
    if isinstance(file_lines, dict):
        text = _line_text(file_lines, anchor["path"], anchor["line"])
        if text is _MISSING:
            return anchor, True
        anchor["line_hash"] = content_hash(text)
    return anchor, False


def _is_outdated(anchor: dict | None, file_lines, source_outdated: bool,
                 previous_outdated: bool) -> bool:
    if not anchor:
        return bool(source_outdated or previous_outdated)
    if str(anchor.get("side") or "").upper() == "LEFT":
        return True
    if isinstance(file_lines, dict):
        line_hash = anchor.get("line_hash")
        if line_hash:
            text = _line_text(file_lines, anchor["path"], anchor["line"])
            if text is _MISSING or content_hash(text) != line_hash:
                return True
            return bool(source_outdated)
        # No content proof was recorded at creation; an explicit GitLab
        # outdated signal is the only safe evidence we have.
        return bool(source_outdated or previous_outdated)
    return bool(source_outdated or previous_outdated)
