"""Structured refresh summary and human-readable Russian table.

The refresh result has two faces: compact JSON facts for callers and one
plain-text table an operator can compare with the GitLab MR at a glance.
Both are derived from the same observed facts so they can never disagree.
"""

from __future__ import annotations

SUMMARY_SCHEMA = "mirror-mr-summary/1"


def _one_line(text: str) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\n", " / ")
    return value if value else "—"


def _status(branch: dict) -> str:
    mark = "обновлено" if branch.get("updated") else "без изменений"
    return f"{branch.get('branch')} @ {str(branch.get('sha') or '')[:12]} ({mark})"


def build_summary(*, mr_iid: int, mr_url: str, pr_number: int, pr_url: str,
                  base: dict, head: dict, title: str, description: str,
                  draft: bool, open_discussions: int | None,
                  open_notes: int | None, outdated_copies: int | None,
                  local_preserved: int | None, discussions_mode: str,
                  counts: dict | None, changed: bool,
                  partial_failure: str | None = None,
                  pending_counts: dict | None = None,
                  discussions_skipped: bool = False) -> dict:
    """Build the structured summary plus the required table string."""

    skipped = bool(discussions_skipped or discussions_mode == "none")
    applied = None
    pending = None
    if not skipped:
        counts = dict(counts or {})
        applied = {name: int(counts.get(name, 0)) for name in
                   ("create", "add_reply", "update", "delete", "hide",
                    "restore", "noop")}
        pending_source = pending_counts if pending_counts is not None else {}
        pending = {name: int(pending_source.get(name, 0))
                   for name in applied}
        changed = bool(changed or applied["create"] or applied["add_reply"]
                       or applied["update"] or applied["delete"]
                       or applied["hide"] or applied["restore"])
    else:
        changed = bool(changed)
    if skipped:
        opening = notes = outdated = preserved = None
    else:
        opening, notes = int(open_discussions), int(open_notes)
        outdated, preserved = int(outdated_copies), int(local_preserved)
    if partial_failure:
        rereview = f"требуется — синхронизация прервана: {partial_failure}"
        rereview_needed = True
    elif changed:
        rereview = "требуется — копия обновлена до текущего состояния MR"
        rereview_needed = True
    else:
        rereview = "не требуется — копия совпадает с MR"
        rereview_needed = False
    summary = {
        "schema": SUMMARY_SCHEMA,
        "mrIid": int(mr_iid),
        "mrUrl": mr_url,
        "prNumber": int(pr_number),
        "prUrl": pr_url,
        "mrRef": f"MR !{int(mr_iid)} -> PR #{int(pr_number)}",
        "base": base,
        "branch": head,
        "title": title,
        "description": description,
        "draft": bool(draft),
        "openDiscussions": opening,
        "openNotes": notes,
        "outdatedCopies": outdated,
        "localPreserved": preserved,
        "discussionsMode": "none" if skipped else discussions_mode,
        "discussionsSkipped": skipped,
        "actions": applied,
        "pendingActions": pending,
        "changed": bool(changed),
        "needsReReview": rereview_needed,
        "partialFailure": partial_failure,
    }
    if skipped:
        shown = "пропущено (--discussions none)"
    else:
        shown = None
    lines = [
        f"MR !{int(mr_iid)} -> PR #{int(pr_number)}",
        f"База: {_status(base)}",
        f"Ветка: {_status(head)}",
        f"Заголовок: {_one_line(title)}",
        f"Описание: {_one_line(description)}",
        f"Открытые обсуждения: {shown if skipped else opening}",
        f"Сообщения в них: {shown if skipped else notes}",
        f"Устаревшие копии: {shown if skipped else outdated}",
        f"Повторное ревью: {rereview}",
    ]
    summary["table"] = "\n".join(lines)
    return summary


__all__ = ["SUMMARY_SCHEMA", "build_summary"]
