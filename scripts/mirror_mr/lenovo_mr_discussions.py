"""Lenovo side: read-only GitLab discussion/diff reader for mirror refresh.

Only GET requests through the canonical t-gitlab transport are made.  There
is no write endpoint, no mutation method, and no token handling here: the
GitLab discussion is always the immutable source of truth for the mirror.
"""

from __future__ import annotations

from urllib.parse import quote as _quote

from mirror_mr_anchor import _discussion_identity, validate_gitlab_discussions
from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_discussions import normalise_gitlab_discussions

MAX_PAGES = 1000


def discussions_endpoint(project: str, iid: int, page: int | None = None,
                         per_page: int = 100) -> str:
    base = (f"projects/{_quote(project, safe='')}"
            f"/merge_requests/{int(iid)}/discussions")
    if page is None:
        return base
    return f"{base}?per_page={int(per_page)}&page={int(page)}"


def read_discussions(request: dict, get) -> list[dict]:
    """Read all GitLab discussion pages and return normalised read-only records."""

    project = request["gitlabProject"]
    iid = int(request["mrIid"])
    per_page = 100
    all_items: list[dict] = []
    seen_ids: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        endpoint = discussions_endpoint(project, iid, page=page,
                                        per_page=per_page)
        try:
            data = get(request["gitlabHost"], endpoint)
        except Stop as stop:
            raise stop
        except Exception as error:  # transport adapters raise their own errors
            raise Stop("discussions-unreadable",
                       detail=f"discussion read failed: {error}"[:DETAIL_MAX])
        if isinstance(data, dict):
            data = data.get("discussions", data.get("items"))
        if not isinstance(data, list):
            raise Stop("discussions-unreadable",
                       detail="GitLab discussions response is not an array")
        validate_gitlab_discussions(data)
        added = 0
        for index, item in enumerate(data):
            disc_id = _discussion_identity(item, index)
            if disc_id in seen_ids:
                continue
            seen_ids.add(disc_id)
            all_items.append(item)
            added += 1
        if len(data) < per_page:
            return normalise_gitlab_discussions(all_items)
        if added == 0:
            raise Stop("discussions-unreadable",
                       detail=f"full discussion page {page} repeated without progress")
    raise Stop("discussions-unreadable",
               detail="discussion page limit reached without a terminal page")


__all__ = ["discussions_endpoint", "read_discussions"]
