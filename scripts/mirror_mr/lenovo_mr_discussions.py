"""Lenovo side: read-only GitLab discussion/diff reader for mirror refresh.

Only GET requests through the canonical t-gitlab transport are made.  There
is no write endpoint, no mutation method, and no token handling here: the
GitLab discussion is always the immutable source of truth for the mirror.
"""

from __future__ import annotations

from urllib.parse import quote as _quote

from mirror_mr_common import DETAIL_MAX, Stop
from mirror_mr_discussions import normalise_gitlab_discussions


def discussions_endpoint(project: str, iid: int) -> str:
    return (f"projects/{_quote(project, safe='')}"
            f"/merge_requests/{int(iid)}/discussions")


def read_discussions(request: dict, get) -> list[dict]:
    """Read GitLab discussions and return normalised read-only records."""

    endpoint = discussions_endpoint(request["gitlabProject"],
                                    int(request["mrIid"]))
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
    return normalise_gitlab_discussions(data)


__all__ = ["discussions_endpoint", "read_discussions"]
