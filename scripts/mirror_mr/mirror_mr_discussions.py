"""Pure discussion mapping and diff planning for ``mirror-mr discussions``.

One mapping entity is stored per GitLab note (the root note of a discussion and
every reply).  The planner compares read-only GitLab discussion data against
the stored mapping and emits explicit actions: create, add_reply, update,
delete/hide, restore, or noop.  It never talks to a remote and never mutates
GitLab; applying a plan only calls the GitHub side through ``github_ops``.
"""

from __future__ import annotations

import copy

from mirror_mr_anchor import (_is_outdated, _make_anchor, content_hash,
                              normalise_gitlab_discussions)
from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_map import (MAP_SCHEMA, REQUIRED_ENTITY_FIELDS,
                           _validate_map_data, key_of, load_map, save_map)  # noqa: E402

SUMMARY_SCHEMA = "mirror-mr-discussions-summary/1"
POST_INTENT_FIELD = "post_intent"
DELETE_INTENT_FIELD = "delete_intent"
MODES = ("open-only", "review")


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


def _thread_namespace(value) -> str | None:
    text = str(value or "")
    for prefix, namespace in (("gh-thread-", "review"),
                              ("issue-thread-", "issue")):
        if text.startswith(prefix) and len(text) > len(prefix):
            return namespace
    return None


def _row_is_review(row: dict) -> bool:
    if "is_review" in row:
        return bool(row.get("is_review"))
    namespace = _thread_namespace(row.get("thread_id"))
    if namespace is not None:
        return namespace == "review"
    return bool(row.get("path") and row.get("line"))


def _comment_namespace(item: dict, *, entity: bool = False) -> str:
    if entity:
        namespace = _thread_namespace(item.get("github_thread_id"))
        if namespace is not None:
            return namespace
        if "is_review" in item:
            return "review" if item.get("is_review") else "issue"
        anchor = item.get("anchor")
        if isinstance(anchor, dict) and anchor.get("path") \
                and anchor.get("line"):
            return "review"
        return "issue"
    return "review" if _row_is_review(item) else "issue"


def _row_comment_key(row: dict) -> tuple | None:
    row_id = _row_comment_id(row)
    if row_id is None:
        return None
    return (_comment_namespace(row), row_id)


def _entity_comment_key(entity: dict) -> tuple | None:
    raw_id = entity.get("github_comment_id")
    try:
        comment_id = int(raw_id) if raw_id is not None else None
    except (TypeError, ValueError):
        return None
    if comment_id is None:
        return None
    return (_comment_namespace(entity, entity=True), comment_id)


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
    expected_side = str(intent.get("side") or "").upper()
    row_side = str(row.get("side") or "").upper()
    if expected_side and row_side and expected_side != row_side:
        return False
    expected = intent.get("line")
    try:
        row_lines = {int(value) for value in
                     (row.get("line"), row.get("original_line"))
                     if value is not None}
        expected_line = int(expected) if expected is not None else None
    except (TypeError, ValueError):
        return False
    if expected_line is not None and expected_line not in row_lines:
        return False
    expected_commit = str(intent.get("commit_id") or "").strip().lower()
    if expected_commit:
        row_commits = {str(value).strip().lower() for value in
                       (row.get("commit_id"), row.get("original_commit_id"))
                       if value}
        if row_commits and expected_commit not in row_commits:
            return False
    return True


def _row_matches_intent(row: dict, intent: dict, mapped_keys: set) -> bool:
    row_id = _row_comment_id(row)
    if row_id is None:
        return False
    if _row_comment_key(row) in mapped_keys or row_id in mapped_keys:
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
    parent_thread = str(intent.get("parent_thread_id") or "")
    parent_namespace = _thread_namespace(parent_thread)
    if parent_namespace is not None \
            and parent_namespace != ("review" if is_review else "issue"):
        return False
    if parent_id is not None and row_id == parent_id:
        return False
    if parent is not None and parent != "":
        try:
            return parent_id is not None and int(parent) == parent_id
        except (TypeError, ValueError):
            return False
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
                       parent: dict | None, anchor: dict | None,
                       side: str | None = None) -> dict:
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
        "path": path, "line": line, "side": side, "commit_id": commit,
        "outdated": bool(outdated), "is_root": bool(is_root),
        "parent_key": list(parent_key) if parent_key else None,
        "parent_comment_id": parent_comment_id,
        "parent_thread_id": parent_thread_id,
    }


def _looks_normalised(discussions: list) -> bool:
    """True when input is already the output of ``normalise_gitlab_discussions``.

    Raw GitLab discussions carry ``notes`` with ``id`` and no ``anchor``/
    ``closed`` keys; normalised notes carry ``note_id``, ``anchor`` and
    ``closed``.
    """

    if not isinstance(discussions, list) or not discussions:
        return False
    for discussion in discussions:
        if not isinstance(discussion, dict):
            return False
        discussion_id = discussion.get("discussion_id")
        if isinstance(discussion_id, bool) \
                or not isinstance(discussion_id, (str, int)):
            return False
        if isinstance(discussion_id, int):
            if discussion_id <= 0:
                return False
        elif not discussion_id.strip():
            return False
        notes = discussion.get("notes")
        if not isinstance(notes, list):
            return False
        for note in notes:
            if not isinstance(note, dict) or not all(
                    key in note for key in ("note_id", "anchor", "closed")):
                return False
            note_id = note.get("note_id")
            if isinstance(note_id, bool) or not isinstance(note_id, int) \
                    or note_id <= 0:
                return False
    return True


def plan_discussion_sync(map_data: dict, *, mr_iid: int, pr_number: int,
                         source_revision: str, discussions: list,
                         file_lines=None, mode: str = "open-only") -> dict:
    """Compute the deterministic action plan; pure, no remote calls."""

    if mode not in MODES:
        raise Stop("usage", code=2, detail=f"--mode must be one of {MODES}")
    target_pr = int(pr_number)
    validated_entities = _validate_map_data(
        map_data, expected_mr_iid=int(mr_iid),
        expected_pr_number=target_pr)
    normalised = discussions if _looks_normalised(discussions) \
        else normalise_gitlab_discussions(discussions)
    work: dict[tuple, dict] = {}
    order: list[tuple] = []
    for raw_entity in validated_entities:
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
        has_open_notes = not disc_closed and any(
            isinstance(note, dict) and not note.get("closed")
            for note in notes)
        if not disc_closed:
            open_discussions += 1
            open_notes += sum(1 for note in notes
                              if isinstance(note, dict)
                              and not note.get("closed"))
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
            if index == 0 and has_open_notes:
                # A discussion with a surviving open note needs a viable root
                # before any reply is mirrored; a resolved root cannot be
                # skipped or deleted while an open reply still targets it.
                note_closed = False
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
           "DELETE_INTENT_FIELD",
           "REQUIRED_ENTITY_FIELDS", "content_hash", "key_of", "load_map",
           "save_map", "normalise_gitlab_discussions", "plan_discussion_sync"]
