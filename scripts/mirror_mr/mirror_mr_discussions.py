"""Pure discussion mapping and diff planning for ``mirror-mr discussions``.

One mapping entity is stored per GitLab note (the root note of a discussion and
every reply).  The planner compares read-only GitLab discussion data against
the stored mapping and emits explicit actions: create, add_reply, update,
delete/hide, restore, or noop.  It never talks to a remote and never mutates
GitLab; applying a plan only calls the GitHub side through ``github_ops``.
"""

from __future__ import annotations

import copy
import hashlib
import os
import tempfile
from pathlib import Path

from mirror_mr_common import Stop

MAP_SCHEMA = "mirror-mr-discussion-map/1"
SUMMARY_SCHEMA = "mirror-mr-discussions-summary/1"
POST_INTENT_FIELD = "post_intent"
MODES = ("open-only", "review")
REQUIRED_ENTITY_FIELDS = (
    "gitlab_mr_iid", "gitlab_discussion_id", "gitlab_note_id",
    "github_pr_number", "github_thread_id", "github_comment_id",
    "content_hash", "source_revision", "last_synced_at",
)
_MISSING = object()


def content_hash(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def key_of(entity: dict) -> tuple:
    return (int(entity["gitlab_mr_iid"]), str(entity["gitlab_discussion_id"]),
            int(entity["gitlab_note_id"]))


def _intent_hashes(intent: dict) -> set:
    hashes = {str(intent["rendered_hash"])} if intent.get("rendered_hash") \
        else set()
    prior = intent.get("prior_rendered_hashes")
    if isinstance(prior, list):
        hashes.update(str(item) for item in prior if item)
    return hashes


def _row_comment_id(row: dict):
    raw = row.get("id")
    raw = row.get("comment_id") if raw is None else raw
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _row_is_review(row: dict) -> bool:
    if "is_review" in row:
        return bool(row.get("is_review"))
    thread_id = str(row.get("thread_id") or "")
    if thread_id.startswith("issue-thread-"):
        return False
    if thread_id.startswith("gh-thread-"):
        return True
    return bool(row.get("path") and row.get("line"))


def _row_thread_id(row: dict) -> str:
    if row.get("thread_id"):
        return str(row["thread_id"])
    row_id = _row_comment_id(row)
    if row_id is None:
        return ""
    prefix = "gh-thread-" if _row_is_review(row) else "issue-thread-"
    return prefix + str(row_id)


def _anchor_matches(row: dict, intent: dict) -> bool:
    path = intent.get("path")
    if not path:
        return not row.get("path") and row.get("line") in (None, 0)
    if str(row.get("path") or "") != str(path):
        return False
    expected, raw_line = intent.get("line"), row.get("line")
    try:
        row_line = int(raw_line) if raw_line is not None else None
        expected_line = int(expected) if expected is not None else None
    except (TypeError, ValueError):
        return False
    return expected_line is None or row_line == expected_line


def _row_matches_intent(row: dict, intent: dict, mapped_ids: set) -> bool:
    row_id = _row_comment_id(row)
    if row_id is None or row_id in mapped_ids:
        return False
    if content_hash(str(row.get("body") or "")) not in _intent_hashes(intent):
        return False
    is_review = _row_is_review(row)
    parent = row.get("in_reply_to_id")
    if intent.get("is_root"):
        if parent not in (None, 0, "", "0"):
            return False
        expected = bool(intent.get("path") and intent.get("line"))
        if is_review != expected:
            return False
        if expected:
            return _anchor_matches(row, intent)
        return not row.get("path") and not row.get("line")
    raw_parent = intent.get("parent_comment_id")
    try:
        parent_id = int(raw_parent) if raw_parent is not None else None
    except (TypeError, ValueError):
        parent_id = None
    if parent_id is not None and row_id == parent_id:
        return False
    if parent is not None and parent != "":
        try:
            return parent_id is not None and int(parent) == parent_id
        except (TypeError, ValueError):
            return False
    parent_thread = str(intent.get("parent_thread_id") or "")
    if parent_thread.startswith("gh-thread-"):
        return is_review and _row_thread_id(row) == parent_thread
    if parent_thread.startswith("issue-thread-"):
        if is_review:
            return False
        if _row_thread_id(row) == parent_thread:
            return True
        # Issue replies are separate issue comments with no parent link.
        return parent_id is not None and row_id > parent_id
    return bool(parent_thread) and _row_thread_id(row) == parent_thread


def _build_post_intent(op: str, rendered: str, path: str | None,
                       line: int | None, commit: str | None,
                       outdated: bool, is_root: bool, parent_key,
                       parent: dict | None, anchor: dict | None) -> dict:
    parent_comment_id = parent_thread_id = None
    if not is_root and isinstance(parent, dict):
        raw_id = parent.get("github_comment_id")
        try:
            parent_comment_id = int(raw_id) if raw_id is not None else None
        except (TypeError, ValueError):
            parent_comment_id = None
        if parent.get("github_thread_id"):
            parent_thread_id = str(parent["github_thread_id"])
    return {
        "op": op, "rendered_hash": content_hash(rendered),
        "anchor": copy.deepcopy(anchor) if anchor else None,
        "path": path, "line": line, "commit_id": commit,
        "outdated": bool(outdated), "is_root": bool(is_root),
        "parent_key": list(parent_key) if parent_key else None,
        "parent_comment_id": parent_comment_id,
        "parent_thread_id": parent_thread_id,
    }


def load_map(path: Path) -> dict:
    path = Path(path)
    if not path.is_file():
        return {"version": MAP_SCHEMA, "entities": []}
    try:
        import json
        data = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    except (OSError, ValueError) as error:
        raise Stop("discussion-map-malformed", detail=str(error)[:400])
    if not isinstance(data, dict) or data.get("version") != MAP_SCHEMA \
            or not isinstance(data.get("entities"), list):
        raise Stop("discussion-map-malformed",
                   detail=f"expected {MAP_SCHEMA} with entities[]")
    for entity in data["entities"]:
        if not isinstance(entity, dict) or not entity.get("gitlab_discussion_id"):
            raise Stop("discussion-map-malformed",
                       detail="mapping entity lacks gitlab_discussion_id")
    return data


def save_map(path: Path, data: dict) -> None:
    """Write the mapping atomically as UTF-8 (Cyrillic is never escaped)."""

    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(handle)
    try:
        Path(temp_name).write_bytes(text.encode("utf-8"))
        os.replace(temp_name, path)
    finally:
        if Path(temp_name).exists():
            Path(temp_name).unlink()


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
        closed = bool(discussion.get("resolved") or discussion.get("closed")
                      or discussion.get("is_resolved")
                      or str(discussion.get("state") or "").lower()
                      in ("resolved", "closed"))
        notes = []
        raw_notes = discussion.get("notes")
        if not isinstance(raw_notes, list):
            raw_notes = [discussion] if discussion.get("body") is not None else []
        for note in raw_notes:
            if not isinstance(note, dict) or note.get("system") is True:
                continue
            try:
                note_id = int(note.get("id") or note.get("note_id"))
            except (TypeError, ValueError):
                continue
            body = str(note.get("body") if note.get("body") is not None else "")
            position = note.get("position") if isinstance(note.get("position"), dict) else {}
            path = str(position.get("new_path") or position.get("old_path")
                       or note.get("path") or "")
            line_raw = (position.get("new_line") if position.get("new_line") is not None
                        else position.get("old_line"))
            if line_raw is None:
                line_raw = note.get("line")
            anchor = None
            try:
                line = int(line_raw)
            except (TypeError, ValueError):
                line = 0
            if path and line > 0:
                anchor = {"path": path, "line": line}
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
    anchor = {"path": str(source_anchor["path"]),
              "line": int(source_anchor["line"]),
              "original_path": str(source_anchor["path"]),
              "original_line": int(source_anchor["line"]),
              "line_hash": None,
              "commit_sha": str(source_revision)}
    if isinstance(file_lines, dict):
        text = _line_text(file_lines, anchor["path"], anchor["line"])
        if text is _MISSING:
            return anchor, True
        anchor["line_hash"] = content_hash(text)
    return anchor, False


def _looks_normalised(discussions: list) -> bool:
    """True when input is already the output of ``normalise_gitlab_discussions``.

    Raw GitLab discussions carry ``notes`` with ``id`` and no ``anchor``/
    ``closed`` keys; normalised notes carry ``note_id``, ``anchor`` and
    ``closed``.
    """

    if not discussions or not isinstance(discussions[0], dict):
        return False
    notes = discussions[0].get("notes")
    if not isinstance(notes, list):
        return False
    return all(isinstance(note, dict) and "note_id" in note and "anchor" in note
               and "closed" in note for note in notes)


def _is_outdated(anchor: dict | None, file_lines, source_outdated: bool,
                 previous_outdated: bool) -> bool:
    if not anchor:
        return bool(source_outdated or previous_outdated)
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


def plan_discussion_sync(map_data: dict, *, mr_iid: int, pr_number: int,
                         source_revision: str, discussions: list,
                         file_lines=None, mode: str = "open-only") -> dict:
    """Compute the deterministic action plan; pure, no remote calls."""

    if mode not in MODES:
        raise Stop("usage", code=2, detail=f"--mode must be one of {MODES}")
    normalised = discussions if _looks_normalised(discussions) \
        else normalise_gitlab_discussions(discussions)
    work: dict[tuple, dict] = {}
    order: list[tuple] = []
    for raw_entity in map_data.get("entities", []):
        entity = copy.deepcopy(raw_entity)
        key = key_of(entity)
        work[key] = entity
        if key not in order:
            order.append(key)
    actions: list[dict] = []
    visited: set[tuple] = set()
    open_discussions = 0
    open_notes = 0
    for discussion in normalised:
        disc_id = str(discussion.get("discussion_id"))
        disc_closed = bool(discussion.get("resolved"))
        notes = discussion.get("notes") or []
        if not disc_closed:
            open_discussions += 1
            open_notes += len(notes)
        root_key = None
        for index, note in enumerate(notes):
            key = (int(mr_iid), disc_id, int(note["note_id"]))
            visited.add(key)
            if index == 0:
                root_key = key
            body = str(note.get("body") or "")
            body_hash = content_hash(body)
            explicit_outdated = bool(note.get("outdated"))
            note_closed = disc_closed or bool(note.get("closed"))
            entity = work.get(key)
            if entity is None:
                if note_closed:
                    continue
                anchor, anchor_outdated = _make_anchor(
                    note.get("anchor"), file_lines, source_revision)
                outdated = bool(explicit_outdated or anchor_outdated)
                entity = {
                    "gitlab_mr_iid": int(mr_iid),
                    "gitlab_discussion_id": disc_id,
                    "gitlab_note_id": int(note["note_id"]),
                    "github_pr_number": int(pr_number),
                    "github_thread_id": None,
                    "github_comment_id": None,
                    "content_hash": body_hash,
                    "source_revision": str(source_revision),
                    "last_synced_at": None,
                    "state": "pending",
                    "is_root": index == 0,
                    "anchor": anchor,
                    "outdated": outdated,
                    "rendered_hash": None,
                }
                work[key] = entity
                if key not in order:
                    order.append(key)
                op = "create" if index == 0 else "add_reply"
                actions.append({
                    "op": op, "key": key, "entity": entity, "body": body,
                    "anchor": copy.deepcopy(anchor), "outdated": outdated,
                    "parent_key": root_key if op == "add_reply" else None,
                    "content_hash": body_hash,
                })
                continue
            previous_outdated = bool(entity.get("outdated", False))
            outdated = _is_outdated(entity.get("anchor"), file_lines,
                                    explicit_outdated, previous_outdated)
            state = str(entity.get("state") or
                        ("active" if entity.get("github_comment_id") else "pending"))
            if note_closed:
                if state == "active" or (mode == "open-only"
                                        and state == "hidden"
                                        and entity.get("github_comment_id")):
                    op = "delete" if mode == "open-only" else "hide"
                    actions.append({
                        "op": op, "key": key, "entity": entity,
                        "body": body, "anchor": copy.deepcopy(entity.get("anchor")),
                        "outdated": outdated, "content_hash": body_hash,
                        "target_state": "deleted" if op == "delete" else "hidden",
                    })
                else:
                    actions.append({"op": "noop", "key": key, "entity": entity,
                                    "reason": "already-closed"})
                continue
            if state in ("hidden", "deleted"):
                parent_key = None
                if not entity.get("is_root", index == 0):
                    parent_key = next((k for k in work if k[0] == int(mr_iid)
                                       and k[1] == disc_id
                                       and work[k].get("is_root")), None)
                actions.append({
                    "op": "restore", "key": key, "entity": entity,
                    "body": body, "anchor": copy.deepcopy(entity.get("anchor")),
                    "outdated": outdated, "content_hash": body_hash,
                    "recreate": state == "deleted",
                    "parent_key": parent_key,
                })
                continue
            if not entity.get("github_comment_id"):
                op = "create" if index == 0 else "add_reply"
                actions.append({
                    "op": op, "key": key, "entity": entity, "body": body,
                    "anchor": copy.deepcopy(entity.get("anchor")), "outdated": outdated,
                    "parent_key": root_key if op == "add_reply" else None,
                    "content_hash": body_hash,
                })
                continue
            edited = body_hash != entity.get("content_hash")
            outdated_changed = outdated != previous_outdated
            if edited or outdated_changed:
                actions.append({
                    "op": "update", "key": key, "entity": entity,
                    "body": body, "anchor": copy.deepcopy(entity.get("anchor")),
                    "outdated": outdated, "content_hash": body_hash,
                    "reason": "edited" if edited else (
                        "outdated" if outdated_changed else "rebind"),
                })
            else:
                actions.append({"op": "noop", "key": key, "entity": entity,
                                "reason": "unchanged"})
    # A mapped entity whose discussion/note disappeared from GitLab is treated
    # like a closed discussion: clean up the copy, never touch GitLab.
    for key in list(order):
        if key in visited:
            continue
        entity = work[key]
        if (int(entity.get("gitlab_mr_iid") or 0) != int(mr_iid)
                or int(entity.get("github_pr_number") or 0) != int(pr_number)):
            continue
        state = str(entity.get("state") or
                    ("active" if entity.get("github_comment_id") else "pending"))
        if state == "active" or (mode == "open-only"
                                 and state == "hidden"
                                 and entity.get("github_comment_id")):
            op = "delete" if mode == "open-only" else "hide"
            actions.append({
                "op": op, "key": key, "entity": entity, "body": "",
                "anchor": copy.deepcopy(entity.get("anchor")),
                "outdated": bool(entity.get("outdated", False)),
                "content_hash": entity.get("content_hash"),
                "target_state": "deleted" if op == "delete" else "hidden",
                "reason": "source-missing",
            })
        else:
            actions.append({"op": "noop", "key": key, "entity": entity,
                            "reason": "already-closed"})
    counts = {name: 0 for name in
              ("create", "add_reply", "update", "delete", "hide",
               "restore", "noop")}
    for action in actions:
        counts[action["op"]] += 1
    entities = [work[key] for key in order if work[key].get("state") != "pending"]
    outdated_copies = sum(1 for entity in entities
                          if entity.get("state") != "deleted"
                          and entity.get("outdated"))
    return {
        "actions": actions, "work": work, "order": order,
        "counts": counts, "open_discussions": open_discussions,
        "open_notes": open_notes, "outdated_copies": outdated_copies,
        "normalised": normalised,
    }

__all__ = ["MAP_SCHEMA", "SUMMARY_SCHEMA", "MODES", "POST_INTENT_FIELD",
           "REQUIRED_ENTITY_FIELDS", "content_hash", "key_of", "load_map",
           "save_map", "normalise_gitlab_discussions", "plan_discussion_sync"]
