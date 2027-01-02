"""Exact simple-invocation matching for fleet failure classification."""

from __future__ import annotations

import json
import shlex
from typing import Any, Iterator

SKIP_TEXT_KEYS = {
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "id", "item_id", "itemId", "call_id", "callId", "path", "file",
    "filename", "cwd", "root", "repo", "repository", "sha", "sha256", "hash", "digest", "timestamp",
    "created_at", "recorded_at", "updated_at", "started_at", "ended_at",
}
_COMMAND_KEYS = {"command", "cmd", "argv"}
_SHELL_CHARS = set(";|&<>()`$\n\r")


class CommandText(str):
    def __new__(cls, value: str, argv: list[str] | None = None):
        item = super().__new__(cls, value)
        item.argv = list(argv) if argv is not None else None
        return item


def _walk(value: Any, key: str | None = None) -> Iterator[str]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            if child_key in SKIP_TEXT_KEYS:
                continue
            yield from _walk(child, str(child_key))
    elif isinstance(value, (list, tuple)):
        if key in _COMMAND_KEYS:
            if all(isinstance(token, str) for token in value) and value:
                argv = list(value)
                yield CommandText(json.dumps(argv, ensure_ascii=True), argv)
            return
        for child in value:
            yield from _walk(child, key)
    elif isinstance(value, str):
        if not value.strip():
            return
        yield CommandText(value, None) if key in _COMMAND_KEYS else value


def candidate_texts(value: Any) -> Iterator[str]:
    yield from _walk(value)
    if isinstance(value, dict) and isinstance(value.get("arguments"), str):
        try:
            arguments = json.loads(value["arguments"])
        except (ValueError, TypeError):
            return
        yield from _walk(arguments)


def _shell_tokens(command: str) -> list[str] | None:
    stripped = command.strip()
    if not stripped or stripped[0] in "'\"" or any(ch in stripped for ch in _SHELL_CHARS):
        return None
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return None
    return tokens or None


def invocation_kind(value: Any) -> str | None:
    if not isinstance(value, CommandText):
        return None
    tokens = value.argv if value.argv is not None else _shell_tokens(value)
    if not tokens:
        return None
    tool, rest = tokens[0], tokens[1:]
    if tool == "t-jira" and "--compact" in rest:
        return "jira-compact"
    if tool == "t-lan" and "--timeout-seconds" in rest:
        return "lan-timeout"
    return None
