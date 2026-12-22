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

# Status-only module wiring. queue_metrics_view loads queue_metrics only on
# status metric calls, so only status invocations consume its bytes;
# unconditional imports keep the ordinary broad traversal via the guard check.
_STATUS_DISPATCH_GUARDS = (
    "t_lan/queue_metrics_view:lan_bridge/queue_metrics",
)
STATUS_COMMAND_DISPATCH: dict[tuple[str, str], str] = {
    (f"scripts/{dispatcher}.py", f"scripts/{dependency}.py"): "status"
    for entry in _STATUS_DISPATCH_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}
COMMAND_DISPATCH: dict[tuple[str, str], str | tuple[str, ...]] = {
    **GITLAB_COMMAND_DISPATCH,
    **STATUS_COMMAND_DISPATCH,
}

# These imports are unconditional, but only the listed commands use them.
_UNCONDITIONAL_COMMAND_GUARDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cli:evals", ("eval",)),
    ("core_ci:devplatform", ("overview", "mr-summary")),
    ("core_gate:devplatform", (
        "pipeline-verify", "mr-summary", "merge-mr", "remediation-overview", "remediate-mr",
    )),
    ("core_merge:devplatform", ("merge-mr", "remediation-overview", "remediate-mr")),
    ("core_write:core_approval", ("approve",)),
    ("core_reconcile:core_approval", ("approve",)),
    ("cli_exec:cli_resume", ("resume",)),
    ("cli_exec:auto_merge_cli", ("auto-merge",)),
    ("validate:auto_merge_cli", ("auto-merge",)),
    ("cli_resume:auto_reconcile", ("auto-merge",)),
    ("spec:auto_merge_spec", ("auto-merge", "search", "--help", "surface:spec")),
    ("search_cli:intent_search", ("search",)),
    ("spec:workflows", ("workflows",)),
    ("render_help:workflows", ("workflows",)),
    ("cli_exec:auto_lock", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "transfer-review",
    )),
    ("cli_exec:core_write", ("reply", "resolve", "comment-line", "approve")),
    ("cli_resume:core_write", ("reply", "resolve", "comment-line", "approve")),
    ("cli_exec:core_reconcile", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "create-mr", "job-retry", "remediate-mr",
        "transfer-review",
    )),
    ("cli_resume:core_reconcile", (
        "reply", "resolve", "comment-line", "set-draft", "close-mr", "append-image",
        "approve", "rebase", "merge-mr", "create-mr", "job-retry", "remediate-mr",
        "transfer-review",
    )),
)
COMMAND_SCOPED_DISPATCH: dict[tuple[str, str], tuple[str, ...]] = {
    (f"scripts/t_gitlab/{dispatcher}.py", f"scripts/t_gitlab/{dependency}.py"): commands
    for entry, commands in _UNCONDITIONAL_COMMAND_GUARDS
    for dispatcher, dependency in (entry.split(":", 1),)
}

# Commands whose words are too common as data literals; require an actual
# argv/CLI invocation (or an explicit operation record command) instead of any
# standalone string constant.
_CONTEXTUAL_COMMANDS = frozenset({"status", "eval", "resume", "approve"})
# Non-command API surfaces that consume a spec entry. Tests using these symbols
# are selected even when they do not invoke the guarded command itself.
_SURFACE_SYMBOLS: dict[str, frozenset[str]] = {
    "surface:spec": frozenset({
        "COMMAND_SPECS", "COMMON_OPTIONS", "MAX_COMMANDS_THRESHOLD", "get_command_spec",
        "AUTO_MERGE_SPEC", "AUTO_MERGE_ACTIONS", "render_json_help", "render_human_help",
    }),
}
_CLI_CALL_NAMES = frozenset({
    "main", "cli", "call_cli", "run_cli", "_run_cli", "cli_main",
})
_PROCESS_CALL_NAMES = frozenset({
    "run", "popen", "check_output", "check_call", "call",
})
_SCRIPT_SUFFIXES = (".py", ".mjs", ".js", ".ps1", ".sh", ".cmd", ".bat", ".exe")

_TOKEN_RE = re.compile(r"""(?:[^\s"'`]+|"[^"]*"|'[^']*'|`[^`]*`)""")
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
    stripped = value.strip()
    if not stripped or stripped == command:
        return False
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
    bindings: dict[str, set[str]] = {}
    path_names: set[str] = set()
    changed = True
    while changed:
        changed = False
        next_bindings = {name: set(values) for name, values in bindings.items()}
        next_path_names = set(path_names)
        for node in ast.walk(tree):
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
    for node in ast.walk(tree):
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
    tree: ast.Module | None = None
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
            argv_tokens = _python_argv_tokens(tree)
    elif rel.endswith((".js", ".mjs")):
        code = _strip_js_comments(src)
        literals = [value for _, value, _ in _js_string_literals(code)]
        argv_tokens = _js_command_tokens(code)
    else:
        return set()
    used: set[str] = set()
    for command in commands:
        if command in _SURFACE_SYMBOLS:
            if tree is not None and _tree_uses_symbols(tree, _SURFACE_SYMBOLS[command]):
                used.add(command)
        elif command in _CONTEXTUAL_COMMANDS:
            if command in argv_tokens or any(
                _shell_uses_command(value, command) for value in literals
            ):
                used.add(command)
        elif any(_literal_uses_command(value, command) for value in literals):
            used.add(command)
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
