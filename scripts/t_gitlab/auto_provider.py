"""Lenovo-side provider facade for scheduled automatic MR maintenance.

Reads and mutation guards live in cohesive sibling modules. Wraps the existing
GitLabClient and guarded operations; reads are paginated and fail closed, and
every mutation re-runs a fresh preflight, checks snapshot drift and thread
digests, then verifies readback. Resolution is a separate explicit
``resolve_discussions`` opt-in and leaves the existing guarded refusal intact.
"""

from __future__ import annotations

from typing import Any

from . import auto_provider_reads as reads
from . import auto_provider_writes as writes
from .gitlab_client import GitLabClient

DEFAULT_HOST = reads.DEFAULT_HOST
MAX_THREADS = reads.MAX_THREADS
MAX_NOTES = reads.MAX_NOTES
_error = reads._error


def user_id(host: str, client: GitLabClient | None = None) -> int:
    """Verify and return the active Lenovo GitLab user id for the given host."""
    return reads.user_id(host, client)


class Provider:
    """Auto-merge provider over the existing Lenovo t_gitlab operations."""

    def __init__(self, client: GitLabClient | None = None) -> None:
        self.client = client if client is not None else GitLabClient()
        self._last_host: str | None = None

    def user_id(self, host: str | None = None) -> int:
        target = host or self._last_host or DEFAULT_HOST
        if not isinstance(target, str) or not target.strip():
            raise _error("invalid_host", "A GitLab host is required to verify the active user")
        return reads.user_id(target.strip().lower(), self.client)

    @staticmethod
    def _config(config: Any) -> dict[str, Any]:
        return reads.config_values(config)

    def _active_user(self, host: str, expected_id: int) -> dict[str, Any]:
        return reads.active_user(self.client, host, expected_id)

    def discover(self, config: dict[str, Any]) -> list[str]:
        urls = reads.discover(self.client, config)
        self._last_host = reads.config_values(config)["host"]
        return urls

    def inspect(self, url: str, config: dict[str, Any]) -> dict[str, Any]:
        result = reads.inspect(self.client, url, config)
        self._last_host = reads.config_values(config)["host"]
        return result

    def perform(
        self,
        action: str,
        url: str,
        config: dict[str, Any],
        snapshot: dict[str, Any],
        discussion_id: str | None = None,
        guard: Any = None,
    ) -> bool:
        result = writes.perform(self.client, action, url, config, snapshot, discussion_id, guard=guard)
        self._last_host = reads.config_values(config)["host"]
        return result
