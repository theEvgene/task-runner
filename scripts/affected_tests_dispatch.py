"""Command-guarded CLI dispatch helpers for affected_tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Callable

from affected_tests_graph import _js_string_literals, _strip_js_comments

# Verified lazy dispatcher:dependency stems under scripts/t_gitlab, reachable
# only for transfer-review. bridge_stage stages input_file only for it.
# Unlisted dynamic or unconditional edges keep ordinary broad traversal.
_DISPATCH_GUARDS = (
    "bridge_runner:transfer_review_evidence",
    "bridge_stage:transfer_review_evidence",
    "cli:transfer_review_evidence",
    "cli_exec:transfer_review_exec",
    "core_reconcile:transfer_review_reconcile",
    "validate:transfer_review_evidence",
    "validate:transfer_review_input",
)
GITLAB_COMMAND_DISPATCH: dict[tuple[str, str], str] = {
    (f"scripts/t_gitlab/{dispatcher}.py", f"scripts/t_gitlab/{dependency}.py"): "transfer-review"
    for entry in _DISPATCH_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}


def _source_used_commands(rel: str, root: Path, patterns: dict[str, re.Pattern[str]]) -> set[str]:
    try:
        src = (root / rel).read_text(encoding="utf-8-sig")
    except OSError:
        return set()
    literals: list[str] = []
    if rel.endswith(".py"):
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            literals = [src]
        else:
            docstrings = {
                id(body[0].value)
                for owner in ast.walk(tree)
                if isinstance(owner, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and (body := owner.body)
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            }
            literals = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings
            ]
    elif rel.endswith((".js", ".mjs")):
        literals = [value for _, value, _ in _js_string_literals(_strip_js_comments(src))]
    else:
        return set()
    return {cmd for cmd, pat in patterns.items() if any(pat.search(value) for value in literals)}


def make_command_filter(
    root: Path,
    forward: dict[str, set[str]],
    dispatch: dict[tuple[str, str], str] = GITLAB_COMMAND_DISPATCH,
) -> Callable[[str], set[str]]:
    """Return a cached test -> commands-used lookup across tests-local deps."""
    patterns = {
        command: re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(command)}(?![A-Za-z0-9_-])")
        for command in set(dispatch.values())
    }
    source_commands: dict[str, set[str]] = {}
    test_commands: dict[str, set[str]] = {}

    def commands_for_test(test: str) -> set[str]:
        if test in test_commands:
            return test_commands[test]
        pending = [test]
        seen: set[str] = set()
        used: set[str] = set()
        while pending:
            rel = pending.pop()
            if rel in seen:
                continue
            seen.add(rel)
            if rel not in source_commands:
                source_commands[rel] = _source_used_commands(rel, root, patterns)
            used.update(source_commands[rel])
            pending.extend(
                dep for dep in forward.get(rel, set())
                if dep.startswith("tests/") and dep not in seen
            )
        test_commands[test] = used
        return used

    return commands_for_test
