"""Checkpointed GitHub apply engine for mirrored discussions.

The pure planner in ``mirror_mr_discussions`` decides what should happen;
this module performs only the GitHub-side mutation, persists the mapping
after every single action, and never calls GitLab.  A failure mid-plan
leaves every completed action checkpointed, so the identical rerun skips
finished copies and continues from the failed action.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone

from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_discussions import (MAP_SCHEMA, MODES, content_hash, key_of,
                                   save_map)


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
                                                   str | None]:
    anchor = entity.get("anchor") if isinstance(entity.get("anchor"), dict) \
        else (fallback_anchor if isinstance(fallback_anchor, dict) else {})
    path = anchor.get("path") or None
    line = anchor.get("line")
    try:
        line = int(line) if line is not None else None
    except (TypeError, ValueError):
        line = None
    commit = str(anchor.get("commit_sha") or source_revision or "") or None
    return (str(path) if path else None, line if line else None, commit)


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
                if work[key].get("state") != "pending"]
    save_map(path, {"version": MAP_SCHEMA, "entities": entities})


def _active_count(work: dict, order: list, attribute: str) -> int:
    if attribute in ("outdated", "hidden"):
        return sum(1 for key in order if work[key].get("state") != "deleted"
                   and bool(work[key].get(attribute))
                   and (attribute != "hidden"
                        or work[key].get("state") == "hidden"))
    return 0


def _call_create(github, repo: str, pr_number: int, rendered: str,
                 path: str | None, line: int | None, commit_id: str | None,
                 outdated: bool, is_root: bool, parent: dict | None) -> dict:
    if is_root:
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
            rendered = render_body(body, outdated, anchor)
            if op in ("create", "add_reply"):
                path, line, commit = _anchor_fields(
                    entity, anchor, source_revision)
                parent = work.get(action.get("parent_key")) \
                    if action.get("parent_key") else None
                is_root = bool(entity.get("is_root", action.get("parent_key")
                                         is None))
                record = _call_create(
                    github, repo, pr_number, rendered, path, line, commit,
                    outdated, is_root, parent)
                entity["anchor"] = copy.deepcopy(anchor) if anchor else None
                entity["outdated"] = outdated
                entity["is_root"] = is_root
                _mark_active(entity, record, rendered,
                             str(action.get("content_hash") or ""),
                             source_revision)
            elif op == "update":
                comment_id = int(entity["github_comment_id"])
                path, line, commit = _anchor_fields(
                    entity, anchor, source_revision)
                record = github.update_discussion_comment(
                    repo, pr_number, comment_id, rendered, path=path,
                    line=line, commit_id=commit, outdated=outdated)
                entity["content_hash"] = str(
                    action.get("content_hash") or entity.get("content_hash"))
                entity["outdated"] = outdated
                entity["state"] = "active"
                entity["rendered_hash"] = content_hash(rendered)
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
                _ = record
            elif op == "delete":
                github.delete_discussion_comment(
                    repo, pr_number, int(entity["github_comment_id"]))
                entity["state"] = "deleted"
                entity["rendered_hash"] = None
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
            elif op == "hide":
                github.hide_discussion_comment(
                    repo, pr_number, int(entity["github_comment_id"]),
                    hidden=True)
                entity["state"] = "hidden"
                entity["source_revision"] = str(source_revision)
                entity["last_synced_at"] = now_iso()
            elif op == "restore":
                parent = work.get(action.get("parent_key")) \
                    if action.get("parent_key") else None
                is_root = bool(entity.get("is_root", parent is None))
                if action.get("recreate") or not entity.get("github_comment_id"):
                    path, line, commit = _anchor_fields(
                        entity, anchor, source_revision)
                    record = _call_create(
                        github, repo, pr_number, rendered, path, line, commit,
                        outdated, is_root, parent)
                else:
                    comment_id = int(entity["github_comment_id"])
                    github.hide_discussion_comment(
                        repo, pr_number, comment_id, hidden=False)
                    path, line, commit = _anchor_fields(
                        entity, anchor, source_revision)
                    record = github.update_discussion_comment(
                        repo, pr_number, comment_id, rendered, path=path,
                        line=line, commit_id=commit, outdated=outdated)
                entity["outdated"] = outdated
                _mark_active(entity, record, rendered,
                             str(action.get("content_hash") or ""),
                             source_revision)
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
        raise Stop("discussion-read-failed", detail=str(error)[:DETAIL_MAX])
    mapped_ids = {int(work[key]["github_comment_id"]) for key in order
                  if work[key].get("github_comment_id") is not None
                  and work[key].get("state") in ("active", "hidden")}
    local_preserved = sum(1 for row in comments
                          if int(row.get("id") or row.get("comment_id"))
                          not in mapped_ids)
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
