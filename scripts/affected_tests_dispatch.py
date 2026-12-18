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

_TOKEN_RE = re.compile(r"""(?:[^\s"'`]+|"[^"]*"|'[^']*'|`[^`]*`)""")
_EXECUTABLE_TOKENS = frozenset({
    "bash", "cmd", "env", "node", "npm", "npx", "pwsh", "py", "python",
    "powershell", "sh", "t-gitlab", "t-gitlab.mjs", "t-gitlab.py",
})
_SCRIPT_SUFFIXES = (".py", ".mjs", ".js", ".ps1", ".sh", ".cmd", ".bat", ".exe")


def _module_name(rel: str) -> str:
    parts = rel[:-3].split("/") if rel.endswith(".py") else rel.split("/")
    if parts and parts[0] == "scripts":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _unconditional_imports(rel: str, root: Path) -> set[str]:
    try:
        tree = ast.parse((root / rel).read_text(encoding="utf-8-sig"), filename=rel)
    except (OSError, SyntaxError):
        return set()
    package_parts = rel[:-3].split("/")[:-1]
    if package_parts and package_parts[0] == "scripts":
        package_parts = package_parts[1:]
    imported: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            imported.update(alias.name for alias in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level:
                anchor = package_parts[: len(package_parts) - (stmt.level - 1)]
                base = ".".join(anchor)
            else:
                base = ""
            module = ".".join(part for part in (base, stmt.module or "") if part)
            if module:
                imported.add(module)
            for alias in stmt.names:
                imported.add(".".join(part for part in (module, alias.name) if part))
    return imported


def active_command_dispatch(
    root: Path,
    dispatch: dict[tuple[str, str], str] = GITLAB_COMMAND_DISPATCH,
) -> dict[tuple[str, str], str]:
    """Drop guards whose dispatcher imports the dependency unconditionally."""
    active: dict[tuple[str, str], str] = {}
    for (dispatcher, dependency), command in dispatch.items():
        dependency_module = _module_name(dependency)
        imported = _unconditional_imports(dispatcher, root)
        conditional = not any(
            name == dependency_module or name.startswith(f"{dependency_module}.")
            for name in imported
        )
        if conditional:
            active[(dispatcher, dependency)] = command
    return active


def _token_value(token: str) -> str:
    if len(token) >= 2 and token[0] in "'\"`" and token[-1] == token[0]:
        return token[1:-1]
    return token


def _is_executable(token: str) -> bool:
    lowered = token.lower()
    base = lowered.replace("\\", "/").rsplit("/", 1)[-1]
    if base in _EXECUTABLE_TOKENS:
        return True
    if base.startswith(("python", "node")):
        return True
    return lowered.endswith(_SCRIPT_SUFFIXES)


def _literal_uses_command(value: str, command: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if stripped == command:
        return True
    for line in stripped.splitlines():
        tokens = [_token_value(match.group(0)) for match in _TOKEN_RE.finditer(line)]
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"&", "&&"} or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
                index += 1
                continue
            break
        if index < len(tokens) and tokens[index] == "env":
            index += 1
            while index < len(tokens) and (tokens[index].startswith("-") or "=" in tokens[index]):
                index += 1
        if index >= len(tokens):
            continue
        if tokens[index] == command:
            remaining = tokens[index + 1 :]
            if not remaining or any(token.startswith("-") for token in remaining):
                return True
            continue
        if not _is_executable(tokens[index]):
            continue
        for pos in range(index + 1, len(tokens)):
            if tokens[pos] != command:
                continue
            remaining = tokens[pos + 1 :]
            if not remaining or any(token.startswith("-") for token in remaining):
                return True
    return False


def _source_used_commands(rel: str, root: Path, commands: set[str]) -> set[str]:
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
    return {
        command for command in commands
        if any(_literal_uses_command(value, command) for value in literals)
    }


def make_command_filter(
    root: Path,
    forward: dict[str, set[str]],
    dispatch: dict[tuple[str, str], str] = GITLAB_COMMAND_DISPATCH,
) -> Callable[[str], set[str]]:
    """Return a cached test -> commands-used lookup across tests-local deps."""
    commands = set(dispatch.values())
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
                source_commands[rel] = _source_used_commands(rel, root, commands)
            used.update(source_commands[rel])
            pending.extend(
                dep for dep in forward.get(rel, set())
                if dep.startswith("tests/") and dep not in seen
            )
        test_commands[test] = used
        return used

    return commands_for_test
