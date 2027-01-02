"""Exact simple-invocation matching for fleet failure classification."""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Iterable, Iterator

SKIP_TEXT_KEYS = {
    "session", "session_id", "sessionId", "sessionID", "thread_id", "threadId", "threadID",
    "conversation_id", "conversationId", "id", "item_id", "itemId", "call_id", "callId", "path", "file",
    "filename", "cwd", "root", "repo", "repository", "sha", "sha256", "hash", "digest", "timestamp",
    "created_at", "recorded_at", "updated_at", "started_at", "ended_at",
    "metadata", "meta", "_meta", "command", "cmd", "argv", "arguments",
}
_COMMAND_KEYS = {"command", "cmd", "argv"}
_SHELL_CHARS = set(";|&<>()`$\n\r")


class CommandText(str):
    def __new__(cls, value: str, argv: list[str] | None = None):
        item = super().__new__(cls, value)
        item.argv = list(argv) if argv is not None else None
        return item


def _walk_text(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            if child_key not in SKIP_TEXT_KEYS:
                yield from _walk_text(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk_text(child)
    elif isinstance(value, str) and value.strip():
        yield value


def _command_texts(value: Any) -> Iterator[CommandText]:
    if isinstance(value, str):
        if value.strip():
            yield CommandText(value, None)
    elif isinstance(value, (list, tuple)) and value:
        if all(isinstance(token, str) for token in value):
            argv = list(value)
            yield CommandText(json.dumps(argv, ensure_ascii=True), argv)
        else:
            yield CommandText(json.dumps(value, ensure_ascii=True, default=str), None)


def _arguments_dict(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    arguments = value.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, TypeError):
            return None
    return arguments if isinstance(arguments, dict) else None


def invocation_texts(value: Any) -> Iterator[CommandText]:
    if not isinstance(value, dict):
        return
    for key in _COMMAND_KEYS:
        yield from _command_texts(value.get(key))
    arguments = _arguments_dict(value)
    if arguments is not None:
        for key in _COMMAND_KEYS:
            yield from _command_texts(arguments.get(key))


def diagnostic_texts(value: Any) -> Iterator[str]:
    yield from _walk_text(value)


def candidate_texts(value: Any) -> Iterator[str]:
    yield from diagnostic_texts(value)
    yield from invocation_texts(value)


_ITEM_OUTPUT_KEYS = ("aggregated_output", "output", "stdout", "stderr", "formatted_output")
_OUTPUT_FIELDS = (*_ITEM_OUTPUT_KEYS, "content")
_TEXT_TYPES = {"text", "input_text", "output_text"}


def _content_text(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        content_type = value.get("type")
        text = value.get("text")
        if (isinstance(content_type, str) and content_type in _TEXT_TYPES
                and isinstance(text, str) and text.strip()):
            yield text


def _text_shape(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        if value.strip():
            yield value
    elif isinstance(value, (list, tuple)):
        for child in value:
            if isinstance(child, str):
                if child.strip():
                    yield child
            else:
                yield from _content_text(child)
    else:
        yield from _content_text(value)


def output_texts(value: Any) -> Iterator[str]:
    if not isinstance(value, dict):
        yield from _text_shape(value)
        return
    matched = False
    for key in _OUTPUT_FIELDS:
        if key in value:
            matched = True
            yield from _text_shape(value[key])
    if not matched:
        yield from _content_text(value)


def normalize_item_type(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def item_outputs(item: dict[str, Any]) -> Iterator[Any]:
    item_type = normalize_item_type(item.get("type"))
    keys = ("result",) if item_type == "mcptoolcall" else _ITEM_OUTPUT_KEYS
    for key in keys:
        if key in item:
            yield item[key]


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
    if "\n" in command or "\r" in command:
        return None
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


def invocation_verdict(values: Iterable[str]) -> str | None:
    candidates = [invocation_kind(value) for value in values if isinstance(value, CommandText)]
    specific = {kind for kind in candidates if kind is not None}
    if not specific:
        return None
    if len(specific) > 1 or any(kind is None for kind in candidates):
        return "generic"
    return next(iter(specific))
