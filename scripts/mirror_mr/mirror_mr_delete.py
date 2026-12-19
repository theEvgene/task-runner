"""Persisted DELETE intent and retry reconciliation for discussion sync.

A lost DELETE response is never guessed from numeric IDs alone: the intent
records the GitHub comment's exact namespace (review vs issue) and ID, and a
retry confirms the outcome from one complete successful PR comment listing.
"""

from __future__ import annotations

from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_discussions import (DELETE_INTENT_FIELD,
                                   _comment_namespace, _row_comment_key,
                                   _thread_namespace)

_NAMESPACES = ("review", "issue")


def _invalid(detail: str) -> Stop:
    return Stop("discussion-recovery-invalid",
                detail=detail[:DETAIL_MAX], code=3, verdict="unknown")


def _unreadable(detail: str) -> Stop:
    return Stop("discussion-recovery-read-failed",
                detail=detail[:DETAIL_MAX], code=3, verdict="unknown")


def _positive_id(value, what: str) -> int:
    if isinstance(value, bool) or value is None:
        raise _invalid(f"{what} is missing")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _invalid(f"{what} is not an integer: {value!r}")
    if number <= 0:
        raise _invalid(f"{what} is not positive: {number}")
    return number


def _thread_for(namespace: str, comment_id: int) -> str:
    prefix = "gh-thread-" if namespace == "review" else "issue-thread-"
    return f"{prefix}{comment_id}"


def delete_intent(entity: dict, pr_number: int) -> dict:
    """Record the exact owned comment identity before issuing a DELETE."""

    comment_id = _positive_id(entity.get("github_comment_id"),
                              "owned GitHub comment id")
    thread_id = entity.get("github_thread_id")
    if thread_id is not None:
        namespace = _thread_namespace(thread_id)
        if namespace is None:
            raise _invalid(
                f"invalid GitHub thread identity: {thread_id!r}")
        effective_thread = str(thread_id)
    else:
        namespace = _comment_namespace(entity, entity=True)
        effective_thread = _thread_for(namespace, comment_id)
    return {
        "op": "delete", "github_pr_number": int(pr_number),
        "github_comment_id": comment_id,
        "github_thread_id": effective_thread, "namespace": namespace,
    }


def _intent_target(intent, entity: dict, pr_number: int) -> dict:
    if not isinstance(intent, dict) or intent.get("op") != "delete":
        raise _invalid("pending delete intent is malformed")
    comment_id = _positive_id(intent.get("github_comment_id"),
                              "pending GitHub comment id")
    raw_pr = intent.get("github_pr_number")
    if raw_pr is not None and _positive_id(raw_pr, "pending PR number") \
            != int(pr_number):
        raise _invalid(
            f"pending delete targets PR #{raw_pr}, not PR #{pr_number}")
    namespace = intent.get("namespace")
    thread_id = intent.get("github_thread_id")
    thread_namespace = _thread_namespace(thread_id) \
        if thread_id is not None else None
    if namespace is None:
        namespace = thread_namespace
    if namespace not in _NAMESPACES:
        raise _invalid(f"pending delete namespace is invalid: {namespace!r}")
    if thread_id is not None and thread_namespace != namespace:
        raise _invalid(
            f"pending delete thread {thread_id!r} disagrees with {namespace}")
    thread_id = str(thread_id) if thread_id is not None \
        else _thread_for(namespace, comment_id)
    stored_id = entity.get("github_comment_id")
    if stored_id is not None \
            and _positive_id(stored_id, "owned GitHub comment id") != comment_id:
        raise _invalid("pending delete disagrees with the mapped comment id")
    stored_thread = entity.get("github_thread_id")
    if stored_thread is not None \
            and _thread_namespace(stored_thread) != namespace:
        raise _invalid("pending delete disagrees with the mapped namespace")
    return {"comment_id": comment_id, "namespace": namespace,
            "thread_id": thread_id}


def _listing_matches(github, repo: str, pr_number: int,
                     target: dict) -> list[dict]:
    try:
        rows = github.list_pr_comments(repo, pr_number)
    except Exception as error:
        raise _unreadable(
            f"cannot verify pending delete for comment "
            f"{target['comment_id']}: {str(error)[:DETAIL_MAX]}")
    if not isinstance(rows, list):
        raise _unreadable("PR comment listing is not a list")
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            raise _unreadable("PR comment listing contains a non-object row")
        raw_id = row.get("id")
        if isinstance(raw_id, bool):
            raise _unreadable("PR comment listing contains an invalid id")
        try:
            row_id = int(raw_id)
        except (TypeError, ValueError):
            raise _unreadable("PR comment listing contains an invalid id")
        if row_id <= 0:
            raise _unreadable("PR comment listing contains a non-positive id")
        row_key = _row_comment_key(row)
        if row_key is None:
            raise _unreadable("PR comment listing row has no namespace")
        if row_key == (target["namespace"], target["comment_id"]):
            matches.append(row)
    return matches


def reconcile_delete_intent(github, repo: str, pr_number: int,
                            entity: dict) -> None:
    """Resolve one persisted DELETE intent from the current PR listing.

    Absence in the exact namespace confirms the deletion. A single present
    match is retried through the namespace-bound owned deletion. Multiple
    matches, an unreadable listing, or a malformed intent stop unknown
    without touching the opposite namespace.
    """

    target = _intent_target(entity.get(DELETE_INTENT_FIELD), entity,
                            pr_number)
    context = f"pending delete for comment {target['comment_id']}"
    matches = _listing_matches(github, repo, pr_number, target)
    if len(matches) > 1:
        raise Stop("discussion-recovery-ambiguous",
                   detail=f"multiple GitHub comments match {context} in "
                          f"{target['namespace']}: {len(matches)} matches",
                   code=3, verdict="unknown")
    if not matches:
        return
    github.delete_discussion_comment(
        repo, pr_number, target["comment_id"],
        thread_id=target["thread_id"])


__all__ = ["delete_intent", "reconcile_delete_intent"]
