"""Checkpointed GitHub apply engine for mirrored discussions.

The pure planner in ``mirror_mr_discussions`` decides what should happen;
this module performs only the GitHub-side mutation, persists the mapping
after every single action, and never calls GitLab.  A failure mid-plan
leaves every completed action checkpointed, so the identical rerun skips
finished copies and continues from the failed action.
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timezone

from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_discussions import (DELETE_INTENT_FIELD, MAP_SCHEMA, MODES,
                                   POST_INTENT_FIELD, _build_post_intent,
                                   _entity_comment_key, _row_comment_id,
                                   _row_comment_key, _row_is_review,
                                   _row_matches_intent, _thread_namespace,
                                   content_hash, key_of, save_map)
from mirror_mr_delete import delete_intent, reconcile_delete_intent


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def render_body(body: str, outdated: bool, anchor: dict | None) -> str:
    """Append the explicit outdated marker; never move the original anchor."""

    text = str(body or "")
    if not outdated:
        return text
    if anchor:
        location = f"{anchor.get('path')}:{anchor.get('line')}"
    else:
        location = "unknown"
    suffix = ("\n\n---\n_Outdated mirror copy — original anchor preserved at "
              f"{location}._")
    if text.endswith(suffix):
        return text
    return text + suffix


def _anchor_fields(entity: dict, fallback_anchor: dict | None,
                   source_revision: str) -> tuple[str | None, int | None,
                                                   str | None, str | None]:
    anchor = entity.get("anchor") if isinstance(entity.get("anchor"), dict) \
        else (fallback_anchor if isinstance(fallback_anchor, dict) else {})
    path = anchor.get("path") or None
    line = anchor.get("line")
    try:
        line = int(line) if line is not None else None
    except (TypeError, ValueError):
        line = None
    if not line or line <= 0:
        line = None
    commit = str(anchor.get("commit_sha") or source_revision or "") or None
    side = str(anchor.get("side") or "RIGHT").upper()
    raw_post = anchor.get("post_path", path)
    post_path = str(raw_post) if raw_post else None
    if not post_path or line is None:
        # The old-side line cannot be represented as a LEFT review
        # anchor, and an unproven replacement line must stay unanchored:
        # never fall back to an inline comment at the same numeric line.
        return None, None, commit, None
    if side == "LEFT":
        return post_path, line, commit, "LEFT"
    return post_path, line, commit, "RIGHT"


def _require_current_fields(entity: dict, key: tuple, pr_number: int) -> None:
    entity.setdefault("gitlab_mr_iid", int(key[0]))
    entity.setdefault("gitlab_discussion_id", str(key[1]))
    entity.setdefault("gitlab_note_id", int(key[2]))
    entity["github_pr_number"] = int(pr_number)
    entity.setdefault("github_thread_id", None)
    entity.setdefault("github_comment_id", None)
    entity.setdefault("content_hash", None)
    entity.setdefault("source_revision", None)
    entity.setdefault("last_synced_at", None)


def _save_progress(path, work: dict, order: list) -> None:
    entities = [work[key] for key in order
                if work[key].get("state") != "pending"
                or work[key].get(POST_INTENT_FIELD)
                or work[key].get(DELETE_INTENT_FIELD)]
    try:
        save_map(path, {"version": MAP_SCHEMA, "entities": entities})
    except Exception as error:
        raise Stop("discussion-checkpoint-failed", detail=(
            "cannot persist discussion map checkpoint: "
            f"{str(error)[:DETAIL_MAX]}"), code=3, verdict="unknown") from error


def _active_count(work: dict, order: list, attribute: str) -> int:
    if attribute in ("outdated", "hidden"):
        return sum(1 for key in order if work[key].get("state") != "deleted"
                   and bool(work[key].get(attribute))
                   and (attribute != "hidden"
                        or work[key].get("state") == "hidden"))
    return 0


def _call_create(github, repo: str, pr_number: int, rendered: str,
                 path: str | None, line: int | None, commit_id: str | None,
                 outdated: bool, is_root: bool, parent: dict | None,
                 side: str | None = None) -> dict:
    if is_root:
        if side == "LEFT":
            return github.create_discussion_comment(
                repo, pr_number, rendered, path=path, line=line,
                commit_id=commit_id, outdated=bool(outdated), side="LEFT")
        return github.create_discussion_comment(
            repo, pr_number, rendered, path=path, line=line,
            commit_id=commit_id, outdated=bool(outdated))
    if not parent or not parent.get("github_comment_id"):
        raise Stop("discussion-parent-missing", detail=(
            "reply has no mirrored thread root to attach to"))
    return github.reply_to_discussion_comment(
        repo, pr_number, str(parent.get("github_thread_id") or ""),
        int(parent["github_comment_id"]), rendered)


def _mark_active(entity: dict, record: dict, rendered: str,
                 body_hash: str, source_revision: str) -> None:
    entity["github_thread_id"] = record.get("thread_id") \
        or entity.get("github_thread_id")
    entity["github_comment_id"] = int(record.get("id")
                                      or record.get("comment_id"))
    entity["content_hash"] = body_hash
    entity["rendered_hash"] = content_hash(rendered)
    entity["source_revision"] = str(source_revision)
    entity["last_synced_at"] = now_iso()
    entity["state"] = "active"


def _match_post_comment(github, repo: str, pr_number: int, work: dict,
                        order: list, key: tuple, intent: dict):
    try:
        comments = github.list_pr_comments(repo, pr_number)
    except Exception as error:
        return "error", error
    if not isinstance(comments, list):
        return "error", "list_pr_comments returned a non-list"
    mapped_keys = set()
    for other_key in order:
        if other_key == key:
            continue
        identity = _entity_comment_key(work[other_key])
        if identity is not None:
            mapped_keys.add(identity)
    mirror_id = work[key].get("mirror_id")
    marker = f"<!-- mirror-mr:{mirror_id} -->" if mirror_id else None
    if intent.get("is_root"):
        expected_namespace = ("review" if intent.get("path")
                              and intent.get("line") else "issue")
    else:
        expected_namespace = _thread_namespace(
            intent.get("parent_thread_id")) or (
            "review" if intent.get("path") and intent.get("line") else "issue")
    matches, conflicts, seen = [], [], set()
    for row in comments:
        if not isinstance(row, dict):
            continue
        row_key = _row_comment_key(row)
        if row_key is None or row_key in seen:
            continue
        matched = _row_matches_intent(row, intent, mapped_keys)
        row_namespace = "review" if _row_is_review(row) else "issue"
        if marker and marker in str(row.get("body") or "") \
                and row_namespace == expected_namespace and not matched:
            conflicts.append(row)
            continue
        if not matched:
            continue
        seen.add(row_key)
        matches.append(row)
    if conflicts:
        return "conflict", conflicts
    if not matches:
        return "none", None
    if len(matches) > 1:
        return "ambiguous", matches
    return "unique", matches[0]


def _stable_thread(expected: str, row_id: int, path: str | None,
                   line: int | None) -> str:
    if expected:
        return expected
    return f"gh-thread-{row_id}" if path and line \
        else f"issue-thread-{row_id}"


def _adopt_recovered_comment(github, repo: str, pr_number: int, map_path,
                             work: dict, order: list, entity: dict, row: dict,
                             intent: dict, rendered: str, path: str | None,
                             line: int | None, commit: str | None,
                             outdated: bool, is_root: bool,
                             parent: dict | None) -> dict:
    row_id = _row_comment_id(row)
    if row_id is None:
        raise Stop("discussion-recovery-invalid", detail=(
            "matched GitHub comment has no stable id"), code=3,
            verdict="unknown")
    expected = (f"gh-thread-{row_id}" if path and line
                else f"issue-thread-{row_id}") if is_root else str(
        intent.get("parent_thread_id")
        or (parent or {}).get("github_thread_id") or "")
    thread_id = _stable_thread(expected, row_id, path, line)
    record = dict(row, id=row_id, comment_id=row_id, thread_id=thread_id)
    if content_hash(str(row.get("body") or "")) == content_hash(rendered):
        return record
    prior = [str(item) for item in intent.get("prior_rendered_hashes") or []
             if item]
    old_hash = intent.get("rendered_hash")
    if old_hash and old_hash not in prior:
        prior.append(str(old_hash))
    intent.update({
        "prior_rendered_hashes": prior,
        "rendered_hash": content_hash(rendered), "path": path, "line": line,
        "commit_id": commit, "outdated": bool(outdated),
        "is_root": bool(is_root),
    })
    entity[POST_INTENT_FIELD] = intent
    _save_progress(map_path, work, order)
    updated = github.update_discussion_comment(
        repo, pr_number, row_id, rendered, path=path, line=line,
        commit_id=commit, outdated=outdated, thread_id=thread_id)
    if isinstance(updated, dict):
        record = dict(updated)
    record = dict(record, id=row_id, comment_id=row_id, thread_id=thread_id)
    return record


def _persist_create_with_recovery(github, repo: str, pr_number: int,
                                  map_path, work: dict, order: list,
                                  key: tuple, op: str, entity: dict,
                                  action: dict, rendered: str, path, line,
                                  commit, outdated: bool, is_root: bool,
                                  parent: dict | None, anchor: dict | None,
                                  side: str | None = None):
    existing = entity.get(POST_INTENT_FIELD)
    if isinstance(existing, dict):
        status, found = _match_post_comment(
            github, repo, pr_number, work, order, key, existing)
        context = f"pending {op} for discussion {key[1]} note {key[2]}"
        if status == "error":
            raise Stop("discussion-recovery-read-failed", detail=(
                f"cannot verify {context}: {str(found)[:DETAIL_MAX]}"),
                code=3, verdict="unknown")
        if status == "conflict":
            ids = ", ".join(str(_row_comment_id(row)) for row in found)
            raise Stop("discussion-recovery-marker-conflict", detail=(
                f"GitHub comment(s) {ids} carry the mirror marker for "
                f"{context} but do not match its creation identity"),
                code=3, verdict="unknown")
        if status == "ambiguous":
            ids = ", ".join(str(_row_comment_id(row)) for row in found)
            raise Stop("discussion-recovery-ambiguous", detail=(
                f"multiple GitHub comments match {context}: {ids}"),
                code=3, verdict="unknown")
        if status == "unique":
            return _adopt_recovered_comment(
                github, repo, pr_number, map_path, work, order, entity, found,
                existing, rendered, path, line, commit, outdated, is_root,
                parent)
        entity.pop(POST_INTENT_FIELD, None)
    if not is_root and (not parent or not parent.get("github_comment_id")):
        raise Stop("discussion-parent-missing", detail=(
            "reply has no mirrored thread root to attach to"))
    intent = _build_post_intent(op, rendered, path, line, commit, outdated,
                                is_root, action.get("parent_key"), parent,
                                anchor, side)
    entity[POST_INTENT_FIELD] = intent
    _save_progress(map_path, work, order)
    return _call_create(github, repo, pr_number, rendered, path, line,
                        commit, outdated, is_root, parent, side)


def sync_discussions(github, repo: str, pr_number: int, map_data: dict,
                     map_path, plan: dict, *, source_revision: str) -> dict:
    """Apply one plan to GitHub with a checkpoint after every action."""

    work = plan["work"]
    order = plan["order"]
    action_keys = {action["key"] for action in plan["actions"]}
    for key in order:
        if key in action_keys:
            _require_current_fields(work[key], key, pr_number)
    results: list[dict] = []
    applied: dict[str, int] = {}
    failed: str | None = None
    for action in plan["actions"]:
        op = action["op"]
        key = action["key"]
        entity = work[key]
        if op == "noop":
            results.append({"op": op, "key": list(key), "status": "noop"})
            applied[op] = applied.get(op, 0) + 1
            continue
        try:
            body = str(action.get("body") or "")
            anchor = action.get("anchor") if isinstance(
                action.get("anchor"), dict) else entity.get("anchor")
            outdated = bool(action.get("outdated",
                                       entity.get("outdated", False)))
            path, line, commit, side = _anchor_fields(
                entity, anchor, source_revision)
            anchor_side = str((anchor or {}).get("side") or "").upper() \
                if isinstance(anchor, dict) else ""
            if anchor_side == "LEFT" and side != "LEFT":
                outdated = True
            rendered = render_body(body, outdated, anchor)
            if op in ("create", "add_reply") or (op == "restore" and not entity.get("github_comment_id")):
                entity.setdefault("mirror_id", uuid.uuid4().hex)
            if entity.get("mirror_id"):
                rendered += f"\n\n<!-- mirror-mr:{entity['mirror_id']} -->"
            if op in ("create", "add_reply"):
                parent = work.get(action.get("parent_key")) \
                    if action.get("parent_key") else None
                is_root = bool(entity.get("is_root", action.get("parent_key")
                                         is None))
                entity["anchor"] = copy.deepcopy(anchor) if anchor else None
                entity["outdated"] = outdated
                entity["is_root"] = is_root
                record = _persist_create_with_recovery(
                    github, repo, pr_number, map_path, work, order, key, op,
                    entity, action, rendered, path, line, commit, outdated,
                    is_root, parent, anchor, side)
                _mark_active(entity, record, rendered,
                             str(action.get("content_hash") or ""),
                             source_revision)
                entity.pop(POST_INTENT_FIELD, None)
            elif op == "update":
                comment_id = int(entity["github_comment_id"])
                record = github.update_discussion_comment(
                    repo, pr_number, comment_id, rendered, path=path,
                    line=line, commit_id=commit, outdated=outdated,
                    thread_id=entity.get("github_thread_id"))
                entity["content_hash"] = str(
                    action.get("content_hash") or entity.get("content_hash"))
                entity["outdated"] = outdated
                entity["state"] = "active"
                entity["rendered_hash"] = content_hash(rendered)
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
                _ = record
            elif op == "delete":
                if entity.get(DELETE_INTENT_FIELD) is not None:
                    reconcile_delete_intent(github, repo, pr_number, entity)
                else:
                    intent = delete_intent(entity, pr_number)
                    entity[DELETE_INTENT_FIELD] = intent
                    _save_progress(map_path, work, order)
                    github.delete_discussion_comment(
                        repo, pr_number, intent["github_comment_id"],
                        thread_id=intent["github_thread_id"])
                entity["state"] = "deleted"
                entity["rendered_hash"] = None
                entity.pop(DELETE_INTENT_FIELD, None)
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
            elif op == "hide":
                github.hide_discussion_comment(
                    repo, pr_number, int(entity["github_comment_id"]),
                    hidden=True, thread_id=entity.get("github_thread_id"))
                entity["state"] = "hidden"
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
            elif op == "restore":
                parent = work.get(action.get("parent_key")) \
                    if action.get("parent_key") else None
                is_root = bool(entity.get("is_root", parent is None))
                if action.get("recreate") or not entity.get("github_comment_id"):
                    entity["anchor"] = copy.deepcopy(anchor) if anchor \
                        else None
                    entity["outdated"] = outdated
                    entity["is_root"] = is_root
                    record = _persist_create_with_recovery(
                        github, repo, pr_number, map_path, work, order, key,
                        op, entity, action, rendered, path, line, commit,
                        outdated, is_root, parent, anchor, side)
                else:
                    comment_id = int(entity["github_comment_id"])
                    github.hide_discussion_comment(
                        repo, pr_number, comment_id, hidden=False,
                        thread_id=entity.get("github_thread_id"))
                    record = github.update_discussion_comment(
                        repo, pr_number, comment_id, rendered, path=path,
                        line=line, commit_id=commit, outdated=outdated,
                        thread_id=entity.get("github_thread_id"))
                entity["outdated"] = outdated
                _mark_active(entity, record, rendered,
                             str(action.get("content_hash") or ""),
                             source_revision)
                entity.pop(POST_INTENT_FIELD, None)
            else:
                raise Stop("discussion-plan-invalid",
                           detail=f"unknown action {op}")
            applied[op] = applied.get(op, 0) + 1
            results.append({"op": op, "key": list(key), "status": "applied"})
            _save_progress(map_path, work, order)
        except Stop:
            failed = op
            raise
        except Exception as error:  # GithubError and any unexpected write loss
            failed = op
            # A first read after a lost response may not yet see the POST.
            # Retain its identity until the next recovery attempt.
            _save_progress(map_path, work, order)
            detail = f"{op} failed for discussion {key[1]} note {key[2]}: " \
                f"{str(error)[:DETAIL_MAX]}"
            raise Stop("discussion-sync-partial", detail=detail, code=3,
                       verdict="unknown")
    _save_progress(map_path, work, order)
    if failed:
        raise Stop("discussion-sync-partial", detail=failed, code=3,
                   verdict="unknown")
    try:
        comments = github.list_pr_comments(repo, pr_number)
    except Exception as error:
        raise Stop("discussion-read-failed", detail=str(error)[:DETAIL_MAX],
                   code=3, verdict="unknown")
    if not isinstance(comments, list):
        raise Stop("discussion-read-failed",
                   detail="comment listing is not an array",
                   code=3, verdict="unknown")
    mapped_keys = {_entity_comment_key(work[key]) for key in order
                   if work[key].get("github_comment_id") is not None
                   and work[key].get("state") in ("active", "hidden")}
    mapped_keys.discard(None)
    local_preserved = sum(1 for row in comments
                          if _row_comment_key(row) not in mapped_keys)
    outdated_copies = sum(1 for key in order
                          if work[key].get("state") in ("active", "hidden")
                          and bool(work[key].get("outdated")))
    return {
        "applied": applied,
        "counts": {name: int(applied.get(name, plan["counts"].get(name, 0)))
                   for name in plan["counts"]},
        "openDiscussions": int(plan["open_discussions"]),
        "openNotes": int(plan["open_notes"]),
        "outdatedCopies": int(outdated_copies),
        "localPreserved": int(local_preserved),
        "actions": results,
    }


__all__ = ["now_iso", "render_body", "sync_discussions"]
