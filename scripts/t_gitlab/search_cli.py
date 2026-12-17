"""Offline `t-gitlab search` validation and dispatch (no auth or bridge)."""

from __future__ import annotations

import argparse
from typing import Any

from .models import EXIT_INVALID, TGitlabError

DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 50


def search_params(args: argparse.Namespace) -> dict[str, Any]:
    query = getattr(args, "query", None)
    if not isinstance(query, str) or not query.strip():
        raise TGitlabError(
            "invalid_search_query",
            "Search query is empty",
            exit_code=EXIT_INVALID,
            hint='Pass --query with a command name or intent, e.g. "search discussions"',
        )
    limit = getattr(args, "limit", None)
    if limit is None:
        limit = DEFAULT_SEARCH_LIMIT
    elif isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise TGitlabError(
            "invalid_search_limit",
            f"Search limit must be an integer between 1 and {MAX_SEARCH_LIMIT}",
            exit_code=EXIT_INVALID,
            hint=f"Pass --limit between 1 and {MAX_SEARCH_LIMIT}",
        )
    return {"query": query, "limit": limit}


def execute_search(params: dict[str, Any]) -> dict[str, Any]:
    """Lazily load the search library and run one offline query."""
    try:
        from .intent_search import search_commands
    except ImportError as exc:
        raise TGitlabError(
            "search_unavailable",
            "Command search library is unavailable",
            exit_code=EXIT_INVALID,
            hint="Install the t-gitlab intent_search module before using search",
        ) from exc
    query = str(params["query"])
    limit = params.get("limit", DEFAULT_SEARCH_LIMIT)
    result = search_commands(query, limit=limit)
    if not isinstance(result, dict):
        raise TGitlabError(
            "invalid_search_result",
            "Search library returned an invalid result",
            exit_code=EXIT_INVALID,
        )
    return result
