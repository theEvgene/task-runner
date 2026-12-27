"""Command-guarded CLI dispatch helpers for affected_tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Callable

from affected_tests_graph import _js_string_literals, _strip_js_comments
from affected_tests_guards import (  # noqa: F401
    COMMAND_DISPATCH,
    COMMAND_SCOPED_DISPATCH,
    GITLAB_COMMAND_DISPATCH,
    STATUS_COMMAND_DISPATCH,
    _CONTEXTUAL_COMMANDS,
    _DISPATCH_GUARDS,
    _STATUS_DISPATCH_GUARDS,
    _SURFACE_SYMBOLS,
    _UNCONDITIONAL_COMMAND_GUARDS,
)

_CLI_CALL_NAMES = frozenset({
    "main", "cli", "call_cli", "run_cli", "_run_cli", "cli_main",
})
_PROCESS_CALL_NAMES = frozenset({
    "run", "popen", "check_output", "check_call", "call",
})
_SCRIPT_SUFFIXES = (".py", ".mjs", ".js", ".ps1", ".sh", ".cmd", ".bat", ".exe")

_TOKEN_RE = re.compile(r"""(?:[^\s"'`]+|"[^"]*"|'[^']*'|`[^`]*`)""")
_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_EXECUTABLE_TOKENS = frozenset({
    "bash", "cmd", "env", "node", "npm", "npx", "pwsh", "py", "python",
    "powershell", "sh", "t-gitlab", "t-gitlab.mjs", "t-gitlab.py",
    "t-lan", "t-lan.mjs", "t-lan.py",
})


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


def command_alternatives(spec: str | tuple[str, ...]) -> tuple[str, ...]:
    """Normalize one dispatch value to the commands that satisfy the edge."""
    return (spec,) if isinstance(spec, str) else tuple(spec)


def active_command_dispatch(
    root: Path,
    dispatch: dict[tuple[str, str], str | tuple[str, ...]] = COMMAND_DISPATCH,
) -> dict[tuple[str, str], str | tuple[str, ...]]:
    """Keep explicit scoped guards and drop implicit guards on unconditional imports."""
    active: dict[tuple[str, str], str | tuple[str, ...]] = dict(COMMAND_SCOPED_DISPATCH)
    for (dispatcher, dependency), command in dispatch.items():
        if (dispatcher, dependency) in active:
            continue
        dependency_module = _module_name(dependency)
        dependency_leaf = dependency_module.rsplit(".", 1)[-1]
        imported = _unconditional_imports(dispatcher, root)
        conditional = not any(
            name == dependency_module
            or name.startswith(f"{dependency_module}.")
            or name == dependency_leaf
            or name.startswith(f"{dependency_leaf}.")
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


def _extract_literal_commands(value: str) -> set[str]:
    stripped = value.strip()
    if not stripped:
        return set()
    found: set[str] = {stripped}
    for line in stripped.splitlines():
        tokens = [_token_value(match.group(0)) for match in _TOKEN_RE.finditer(line)]
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"&", "&&"} or _ENV_ASSIGN_RE.fullmatch(token):
                index += 1
                continue
            break
        if index < len(tokens) and tokens[index] == "env":
            index += 1
            while index < len(tokens) and (tokens[index].startswith("-") or "=" in tokens[index]):
                index += 1
        if index >= len(tokens):
            continue
        last_flag = -1
        for i in range(len(tokens) - 1, index, -1):
            if tokens[i].startswith("-"):
                last_flag = i
                break
        head = tokens[index]
        if index == len(tokens) - 1 or last_flag > index:
            found.add(head)
        if _is_executable(head):
            for pos in range(index + 1, len(tokens)):
                if pos == len(tokens) - 1 or last_flag > pos:
                    found.add(tokens[pos])
    return found


def _literal_uses_command(value: str, command: str) -> bool:
    if command not in value:
        return False
    return command in _extract_literal_commands(value)


def _shell_script_args(tokens: list[str], *, module_flag: bool) -> list[str]:
    """Drop interpreter options and the invoked script/module name."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-c", "/c", "-Command"}:
            return []
        if module_flag and token == "-m":
            return tokens[index + 2 :]
        if token.startswith("-"):
            if token in {"-X", "-W", "--require", "--loader", "--import"}:
                index += 2
            else:
                index += 1
            continue
        return tokens[index + 1 :]
    return []


def _shell_uses_command(value: str, command: str) -> bool:
    """Match a real shell invocation with command at the subcommand position."""
    if command not in value:
        return False
    stripped = value.strip()
    if not stripped or stripped == command:
        return False
    for line in stripped.splitlines():
        tokens = [_token_value(match.group(0)) for match in _TOKEN_RE.finditer(line)]
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"&", "&&"} or _ENV_ASSIGN_RE.fullmatch(token):
                index += 1
                continue
            break
        if index < len(tokens) and tokens[index] == "env":
            index += 1
            while index < len(tokens) and (tokens[index].startswith("-") or "=" in tokens[index]):
                index += 1
        if index >= len(tokens):
            continue
        exe = tokens[index]
        rest = tokens[index + 1 :]
        if exe == command:
            if rest and any(token.startswith("-") for token in rest):
                return True
            continue
        if not _is_executable(exe):
            continue
        base = exe.lower().replace("\\", "/").rsplit("/", 1)[-1]
        if base.startswith("python") or base in {"py", "py.exe"} or base.startswith("py"):
            rest = _shell_script_args(rest, module_flag=True)
        elif base.startswith("node"):
            rest = _shell_script_args(rest, module_flag=False)
        elif base in {"powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe", "bash", "sh"}:
            for token in rest:
                if token.startswith("-") or token.lower() in {"/c", "/k"}:
                    continue
                if _shell_uses_command(token, command):
                    return True
            continue
        for token in rest:
            if token.startswith("-"):
                continue
            if token == command:
                return True
            break
    return False


def _argv_head_values(node: ast.AST, bindings: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return set(bindings.get(node.id, set()))
    if isinstance(node, ast.Starred):
        return _argv_head_values(node.value, bindings)
    if isinstance(node, (ast.List, ast.Tuple)):
        return _argv_head_values(node.elts[0], bindings) if node.elts else set()
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _argv_head_values(node.left, bindings)
        return left or _argv_head_values(node.right, bindings)
    return set()


def _iterable_constants(node: ast.AST) -> set[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return {
            item.value for item in node.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
    return set()


def _is_script_path(value: str) -> bool:
    return value.lower().replace("\\", "/").endswith(_SCRIPT_SUFFIXES)


def _mentions_script_path(node: ast.AST, path_names: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in path_names
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _is_script_path(node.value)
    return any(_mentions_script_path(child, path_names) for child in ast.iter_child_nodes(node))


def _argv_script_command_tokens(
    node: ast.AST,
    bindings: dict[str, set[str]],
    path_names: set[str],
) -> set[str]:
    """Extract the command token immediately after a script path in argv."""
    if not isinstance(node, (ast.List, ast.Tuple)):
        return set()
    elements = node.elts
    for index, item in enumerate(elements):
        if not _mentions_script_path(item, path_names):
            continue
        for candidate in elements[index + 1 :]:
            if isinstance(candidate, ast.Starred):
                continue
            if isinstance(candidate, ast.Constant) and isinstance(candidate.value, str):
                values = {candidate.value}
            elif isinstance(candidate, ast.Name):
                values = set(bindings.get(candidate.id, set()))
            else:
                continue
            non_options = {value for value in values if not value.startswith("-")}
            if non_options:
                return non_options
        return set()
    return set()


def _argv_command_tokens(
    node: ast.AST,
    bindings: dict[str, set[str]],
    path_names: set[str],
) -> set[str]:
    if isinstance(node, ast.Starred):
        return _argv_command_tokens(node.value, bindings, path_names)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return set(bindings.get(node.id, set()))
    if isinstance(node, (ast.List, ast.Tuple)):
        return _argv_head_values(node, bindings) | _argv_script_command_tokens(
            node, bindings, path_names
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return (
            _argv_head_values(node, bindings)
            | _argv_command_tokens(node.left, bindings, path_names)
            | _argv_command_tokens(node.right, bindings, path_names)
        )
    return set()


def _python_argv_tokens(tree: ast.Module) -> set[str]:
    """Return command tokens that appear in real CLI/process argv contexts."""
    assign_nodes: list[ast.AST] = []
    call_return_dict_nodes: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.NamedExpr, ast.For, ast.AsyncFor)) or (
            isinstance(node, ast.AnnAssign) and node.value is not None
        ):
            assign_nodes.append(node)
        elif isinstance(node, (ast.Return, ast.Dict, ast.Call)):
            call_return_dict_nodes.append(node)

    bindings: dict[str, set[str]] = {}
    path_names: set[str] = set()
    changed = True
    while changed:
        changed = False
        next_bindings = {name: set(values) for name, values in bindings.items()}
        next_path_names = set(path_names)
        for node in assign_nodes:
            assignments: list[tuple[ast.AST, ast.AST]] = []
            if isinstance(node, ast.Assign):
                assignments = [(target, node.value) for target in node.targets]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                assignments = [(node.target, node.value)]
            elif isinstance(node, ast.NamedExpr):
                assignments = [(node.target, node.value)]
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                values = _iterable_constants(node.iter)
                if isinstance(node.target, ast.Name) and values:
                    assignments = [(node.target, None)]
                    next_bindings.setdefault(node.target.id, set()).update(values)
            for target, value in assignments:
                if not isinstance(target, ast.Name):
                    continue
                if value is None:
                    continue
                values = _argv_command_tokens(value, bindings, path_names)
                if values:
                    next_bindings.setdefault(target.id, set()).update(values)
                if not isinstance(value, (ast.List, ast.Tuple, ast.Set)) and _mentions_script_path(
                    value, path_names
                ):
                    next_path_names.add(target.id)
        for name, values in next_bindings.items():
            if bindings.get(name) != values:
                bindings[name] = values
                changed = True
        if next_path_names != path_names:
            path_names = next_path_names
            changed = True

    tokens: set[str] = set()
    for node in call_return_dict_nodes:
        if isinstance(node, ast.Return) and isinstance(node.value, (ast.List, ast.Tuple)):
            tokens.update(_argv_head_values(node.value, bindings))
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant) and key.value == "command"
                    and isinstance(value, ast.Constant) and isinstance(value.value, str)
                ):
                    tokens.add(value.value)
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if (
                keyword.arg == "command"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            ):
                tokens.add(keyword.value.value)
        func = node.func
        name = (
            func.id if isinstance(func, ast.Name)
            else func.attr if isinstance(func, ast.Attribute)
            else ""
        )
        lowered = name.lower()
        is_cli = lowered in _CLI_CALL_NAMES or lowered.endswith("cli") or lowered.startswith("cli")
        is_process = lowered in _PROCESS_CALL_NAMES
        if not is_cli and not is_process:
            continue
        if is_cli and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                tokens.add(first.value)
        for arg in node.args:
            if isinstance(arg, (ast.List, ast.Tuple, ast.BinOp, ast.Name)):
                tokens.update(_argv_command_tokens(arg, bindings, path_names))
    return tokens


def _js_command_tokens(code: str) -> set[str]:
    """Return only array-head command strings, not every JS string literal."""
    tokens: set[str] = set()
    for start, value, _ in _js_string_literals(code):
        before = code[:start].rstrip()
        if before.endswith("["):
            tokens.add(value)
    return tokens


def _tree_uses_symbols(tree: ast.Module, symbols: frozenset[str]) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id in symbols)
        or (isinstance(node, ast.Attribute) and node.attr in symbols)
        or (isinstance(node, ast.alias) and node.name in symbols)
        for node in ast.walk(tree)
    )


def _source_used_commands(rel: str, root: Path, commands: set[str]) -> set[str]:
    try:
        src = (root / rel).read_text(encoding="utf-8-sig")
    except OSError:
        return set()
    literals: list[str] = []
    argv_tokens: set[str] = set()
    tree_symbols: set[str] | None = None
    if rel.endswith(".py"):
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            literals = [src]
        else:
            docstrings: set[int] = set()
            str_nodes: list[ast.Constant] = []
            symbols: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    body = node.body
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        docstrings.add(id(body[0].value))
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    str_nodes.append(node)
                elif isinstance(node, ast.Name):
                    symbols.add(node.id)
                elif isinstance(node, ast.Attribute):
                    symbols.add(node.attr)
                elif isinstance(node, ast.alias):
                    symbols.add(node.name)
            literals = [node.value for node in str_nodes if id(node) not in docstrings]
            tree_symbols = symbols
            argv_tokens = _python_argv_tokens(tree)
    elif rel.endswith((".js", ".mjs")):
        code = _strip_js_comments(src)
        js_lits = _js_string_literals(code)
        literals = [value for _, value, _ in js_lits]
        argv_tokens = {
            value for start, value, _ in js_lits if code[:start].rstrip().endswith("[")
        }
    else:
        return set()
    used: set[str] = set()
    contextual_cmds: list[str] = []
    plain_cmds: set[str] = set()
    for command in commands:
        if command in _SURFACE_SYMBOLS:
            if tree_symbols is not None and (tree_symbols & _SURFACE_SYMBOLS[command]):
                used.add(command)
        elif command in _CONTEXTUAL_COMMANDS:
            if command in argv_tokens:
                used.add(command)
            else:
                contextual_cmds.append(command)
        else:
            plain_cmds.add(command)
    if contextual_cmds:
        for value in literals:
            for command in contextual_cmds:
                if command not in used and command in value and _shell_uses_command(value, command):
                    used.add(command)
    if plain_cmds:
        for value in literals:
            if not plain_cmds:
                break
            matched = _extract_literal_commands(value) & plain_cmds
            if matched:
                used.update(matched)
                plain_cmds -= matched
    return used


def make_command_filter(
    root: Path,
    forward: dict[str, set[str]],
    dispatch: dict[tuple[str, str], str | tuple[str, ...]] = COMMAND_DISPATCH,
) -> Callable[[str], set[str]]:
    """Return a cached test -> commands-used lookup across tests-local deps."""
    commands = {
        command
        for spec in dispatch.values()
        for command in command_alternatives(spec)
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
                source_commands[rel] = _source_used_commands(rel, root, commands)
            used.update(source_commands[rel])
            pending.extend(
                dep for dep in forward.get(rel, set())
                if dep.startswith("tests/") and dep not in seen
            )
        test_commands[test] = used
        return used

    return commands_for_test
