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


def _strip_comment(text: str) -> str:
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index]
    return text


def _shell_tokens(command: str) -> list[str] | None:
    stripped = command.strip()
    if not stripped or stripped[0] in "'\"":
        return None
    active = _strip_comment(stripped).strip()
    if not active or active[0] in "'\"" or any(ch in active for ch in _SHELL_CHARS):
        return None
    try:
        tokens = shlex.split(active, posix=True)
    except ValueError:
        return None
    return tokens or None


def _has_option(tokens: list[str], option: str, *, argv: bool) -> bool:
    for token in tokens[1:]:
        if token == "--" or (argv and token.startswith("#")):
            break
        if token == option:
            return True
    return False


def invocation_kind(value: Any) -> str | None:
    if not isinstance(value, CommandText):
        return None
    argv = value.argv is not None
    tokens = value.argv if argv else _shell_tokens(value)
    if not tokens:
        return None
    tool = tokens[0]
    if tool == "t-jira" and _has_option(tokens, "--compact", argv=argv):
        return "jira-compact"
    if tool == "t-lan" and _has_option(tokens, "--timeout-seconds", argv=argv):
        return "lan-timeout"
    return None
