"""Dependency graph extraction helpers for affected_tests (Python AST/imports & JS/ESM)."""

from __future__ import annotations

import ast
import posixpath
import re
from collections import defaultdict
from pathlib import Path

JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+[^'"]*?from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\(\s*['"]([^'"]+)['"]\s*\)|\bimport\s*['"]([^'"]+)['"]"""
)
JS_JOIN_RE = re.compile(r"""\b(?:join|resolve)\s*\(((?:[^()]|\([^)]*\)){1,500})\)""", re.S)
JS_URL_RE = re.compile(r"""new\s+URL\(\s*['"]([^'"]+)['"]""", re.S)
PATH_MENTION_RE = re.compile(r"""['"]([A-Za-z0-9_./-]+\.(?:py|mjs|js|ps1|md|json|sh))['"]""")
JS_PATH_TOKEN_RE = re.compile(r"""^[A-Za-z0-9_./-]+\.(?:py|mjs|js|ps1|md|json|sh)$""")
PLAIN_REPO_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_.-])((?:scripts|docs|skills|tests)/[A-Za-z0-9_./\\-]+\.(?:py|mjs|js|ps1|md|json|sh))""")

REPO_ANCHOR_NAMES = {
    "ROOT": "",
    "REPO_ROOT": "",
    "PROJECT_ROOT": "",
    "BASE_ROOT": "",
    "SCRIPTS_DIR": "scripts",
    "DOCS_DIR": "docs",
    "SKILLS_DIR": "skills",
    "TESTS_DIR": "tests",
}

# These CLI fields contain presentation text, not file contents. Only literal
# values are excluded: help=Path(...).read_text() remains a real input.
DISPLAY_FIELDS = frozenset({"guide", "help", "hint", "summary", "description", "message"})
COMMAND_LITERAL_RE = re.compile(
    r"^(?:&\s|(?:python[\d.]*|node|powershell(?:\.exe)?|pwsh|cmd(?:\.exe)?|"
    r"bash|sh|cat|type|Get-Content)\s|(?:scripts|skills)/[\w./-]+\.(?:py|mjs|js|ps1|sh)(?:\s|$))"
)


def _display_strings(tree: ast.AST) -> set[int]:
    literals: set[int] = set()

    def collect(value: ast.AST) -> None:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            literals.add(id(value))
        elif isinstance(value, (ast.List, ast.Tuple)):
            for item in value.elts:
                collect(item)
        elif isinstance(value, ast.JoinedStr):
            for item in value.values:
                if isinstance(item, ast.Constant):
                    collect(item)

    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in DISPLAY_FIELDS:
            collect(node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in DISPLAY_FIELDS:
                    collect(value)
    return literals


def _posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _normalize_rel(raw: str) -> str:
    cleaned = (raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _index_repo_files(root: Path, virtual_files: list[str] | None = None) -> tuple[dict[str, str], dict[str, list[str]], list[str], set[str]]:
    """Return (module_name_to_relpath, leaf_map, all_sorted_files, disk_files_set)."""
    disk_files: set[str] = set()
    for base_name in ("scripts", "tests", "docs", "skills"):
        base = root / base_name
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if any(part in ("__pycache__", "node_modules", ".git") for part in p.parts):
                continue
            disk_files.add(_posix(p, root))
    for top in ("package.json", "AGENTS.md"):
        if (root / top).is_file():
            disk_files.add(top)

    all_files = set(disk_files)
    for vf in virtual_files or []:
        norm = _normalize_rel(vf)
        if norm and ".." not in norm.split("/"):
            all_files.add(norm)

    sorted_files = sorted(all_files)
    mod_map: dict[str, str] = {}
    leaf_map: dict[str, list[str]] = defaultdict(list)
    for rel in sorted_files:
        if not rel.endswith(".py"):
            continue
        no_ext = rel[:-3]
        parts = no_ext.split("/")
        leaf = parts[-2] if parts[-1] == "__init__" and len(parts) >= 2 else parts[-1]
        if leaf and rel.startswith(("scripts/", "skills/", "tests/")):
            leaf_map[leaf].append(rel)
        for start in range(len(parts)):
            if parts[start] in ("scripts", "tests", "skills"):
                sub = parts[start + 1 :]
                if sub:
                    dotted = ".".join(sub[:-1]) if sub[-1] == "__init__" else ".".join(sub)
                    if dotted:
                        mod_map.setdefault(dotted, rel)
            dotted_full = ".".join(parts[:-1]) if parts[-1] == "__init__" else ".".join(parts)
            if dotted_full:
                mod_map.setdefault(dotted_full, rel)
    return mod_map, leaf_map, sorted_files, disk_files


def _match_leaf(mod: str, rel: str, src: str, leaf_map: dict[str, list[str]]) -> list[str]:
    cands = leaf_map.get(mod, [])
    if not cands:
        return []
    if len(cands) == 1:
        return cands
    rel_parts = set(rel.split("/"))
    matched = [c for c in cands if Path(c).parent.name in src or Path(c).parent.name in rel_parts]
    return matched or cands


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _const_int(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _is_path_file_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func_name = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
        if func_name == "Path" and len(node.args) == 1 and isinstance(node.args[0], ast.Name) and node.args[0].id == "__file__":
            return True
        if func_name == "resolve" and isinstance(node.func, ast.Attribute) and not node.args:
            return _is_path_file_expr(node.func.value)
    return False


def _eval_repo_path(node: ast.AST, anchors: dict[str, str], dir_parts: list[str]) -> str | None:
    if isinstance(node, ast.Name):
        return anchors.get(node.id)
    if isinstance(node, ast.Subscript):
        idx = _const_int(node.slice)
        if idx is not None and idx >= 0 and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            if _is_path_file_expr(node.value.value) and idx <= len(dir_parts):
                return "/".join(dir_parts[: len(dir_parts) - idx])
            base = _eval_repo_path(node.value.value, anchors, dir_parts)
            if base is not None:
                base_parts = [p for p in base.split("/") if p]
                if idx + 1 <= len(base_parts):
                    return "/".join(base_parts[: len(base_parts) - (idx + 1)])
        return None
    if isinstance(node, ast.Attribute):
        if node.attr == "parent":
            if _is_path_file_expr(node.value):
                return "/".join(dir_parts)
            parent_base = _eval_repo_path(node.value, anchors, dir_parts)
            if parent_base:
                return "/".join(parent_base.split("/")[:-1])
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _eval_repo_path(node.left, anchors, dir_parts)
        seg_raw = _const_str(node.right)
        if left is None or seg_raw is None:
            return None
        seg = _normalize_rel(seg_raw)
        if not seg or ".." in seg.split("/"):
            return None
        return f"{left}/{seg}".strip("/") if left else seg
    if isinstance(node, ast.Call):
        func_name = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
        if func_name == "resolve" and isinstance(node.func, ast.Attribute) and not node.args:
            return _eval_repo_path(node.func.value, anchors, dir_parts)
        if func_name in ("Path", "join") and node.args:
            base = _eval_repo_path(node.args[0], anchors, dir_parts)
            if base is None:
                return None
            cur = base
            for arg in node.args[1:]:
                seg_raw = _const_str(arg)
                if seg_raw is None:
                    return None
                seg = _normalize_rel(seg_raw)
                if ".." in seg.split("/"):
                    return None
                if seg:
                    cur = f"{cur}/{seg}".strip("/") if cur else seg
            return cur
    return None


def _advisory_string_ids(rel: str, tree: ast.Module) -> set[int]:
    """Literal routing guidance is output metadata, not a runtime file input.

    Limit exclusions to verified metadata sites. An import, file read or
    subprocess argument elsewhere in the same source remains a dependency.
    """
    ignored: set[int] = set()
    if rel == "scripts/t_lan/workflows.py":
        # BOUNDARY_RULES is serialized into help/workflows; its literal values
        # name other tools precisely because t-lan does not execute them.
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign):
                targets, value = [stmt.target], stmt.value
            else:
                continue
            if (
                any(isinstance(target, ast.Name) and target.id == "BOUNDARY_RULES"
                    for target in targets)
                and isinstance(value, ast.Dict)
            ):
                ignored.update(id(item) for item in value.values
                               if _const_str(item) is not None)
    elif rel == "scripts/t_lan/packing.py":
        # TLanError.hint is redacted and serialized, not dispatched.
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "TLanError"):
                ignored.update(id(keyword.value) for keyword in node.keywords
                               if keyword.arg == "hint" and _const_str(keyword.value) is not None)
    return ignored


def _resolve_py_imports(
    rel: str,
    root: Path,
    mod_map: dict[str, str],
    leaf_map: dict[str, list[str]],
    all_set: set[str],
) -> set[str]:
    deps: set[str] = set()
    p = root / rel
    try:
        src = p.read_text(encoding="utf-8-sig")
    except OSError:
        return deps
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError:
        tree = None

    pkg_parts = rel.split("/")[:-1]
    anchors: dict[str, str] = dict(REPO_ANCHOR_NAMES)
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    hit = False
                    for prefix_match in (alias.name, alias.name.split(".")[0]):
                        if prefix_match in mod_map:
                            deps.add(mod_map[prefix_match])
                            hit = True
                    if not hit:
                        deps.update(_match_leaf(alias.name.split(".")[0], rel, src, leaf_map))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 0:
                    anchor = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    if anchor and anchor[0] in ("scripts", "tests", "skills"):
                        anchor = anchor[1:]
                    candidates = [".".join([*anchor, mod]).strip(".")] if mod else [".".join(anchor)]
                    for alias in node.names:
                        candidates.append(".".join([*anchor, *(mod.split(".") if mod else []), alias.name]).strip("."))
                else:
                    candidates = [mod] + [f"{mod}.{alias.name}" for alias in node.names if mod]
                hit = False
                for cand in candidates:
                    if cand in mod_map:
                        deps.add(mod_map[cand])
                        hit = True
                if not hit and node.level == 0 and mod:
                    deps.update(_match_leaf(mod.split(".")[0], rel, src, leaf_map))

        if rel not in ("scripts/affected_tests.py", "scripts/affected_tests_graph.py") and not rel.startswith("tests/affected_tests/"):
            for stmt in tree.body:
                target_name: str | None = None
                val_node: ast.AST | None = None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    target_name = stmt.targets[0].id
                    val_node = stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    target_name = stmt.target.id
                    val_node = stmt.value
                if target_name and val_node is not None:
                    resolved = _eval_repo_path(val_node, anchors, pkg_parts)
                    if resolved is not None:
                        anchors[target_name] = resolved
                    elif target_name in anchors:
                        anchors.pop(target_name, None)

            docstrings = {
                id(body[0].value)
                for owner in ast.walk(tree)
                if isinstance(owner, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and (body := owner.body)
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            }
            non_runtime_strings = docstrings | _display_strings(tree) | _advisory_string_ids(rel, tree)
            for node in ast.walk(tree):
                if isinstance(node, (ast.BinOp, ast.Call)):
                    cand = _eval_repo_path(node, anchors, pkg_parts)
                    if cand and cand in all_set and cand != rel:
                        deps.add(cand)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in non_runtime_strings:
                    value = node.value.replace("\\/", "/")
                    # Preserve exact paths, quoted paths in child programs,
                    # and executable shell literals. Prose such as "Use
                    # scripts/t-gitlab.py" only prints a route: changing the
                    # mentioned file cannot change that string's contents.
                    candidates = [value, *PATH_MENTION_RE.findall(value)]
                    if COMMAND_LITERAL_RE.match(value.lstrip()):
                        candidates.extend(PLAIN_REPO_PATH_RE.findall(value))
                    for raw in candidates:
                        token = _normalize_rel(raw)
                        if "/" not in token:
                            continue
                        for candidate in (token, f"scripts/{token}", f"docs/{token}"):
                            if candidate in all_set:
                                if candidate != rel:
                                    deps.add(candidate)
                                break
    return deps


from affected_tests_js_lex import decode_js_str as _decode_js_str, scan_js_code_and_strings as _scan_js_code_and_strings


_JS_CMD_HEAD_RE = re.compile(
    r"^(?:python|python3|py|node|pwsh|powershell|cmd|bash|sh|git)(?:\.exe)?$",
    re.IGNORECASE,
)
_JS_SCRIPT_EXT_RE = re.compile(r"\.(?:py|mjs|js|ps1|bat|cmd|sh)$", re.IGNORECASE)


_JS_EXEC_CALL_RE = re.compile(
    r'\b(?:execSync|exec|execFileSync|execFile|spawnSync|spawn)\s*\(\s*[\'"`]__JS_STR_(\d+)__[\'"`]'
)


def _js_command_deps(
    stripped: str, rel: str, all_set: set[str], in_exec_call: bool = False
) -> set[str]:
    """Extract repo-path dependencies from an actual JS command literal (not prose)."""
    cmd_text = stripped.replace('\\"', '"').replace("\\'", "'")
    parts = [t for t in re.split(r'[\s"\';|&()<>]+', cmd_text) if t]
    if not parts:
        return set()
    head = parts[0]
    head_norm = _normalize_rel(re.sub(r"^(?:\$\{_\}[/\\])+", "", head))
    is_direct_script = bool(_JS_SCRIPT_EXT_RE.search(head_norm)) and head_norm in all_set
    if not is_direct_script:
        is_interp = bool(_JS_CMD_HEAD_RE.match(head))
        if not (is_interp or head == "${_}"):
            return set()
        first_pos_idx = next((idx for idx, p in enumerate(parts[1:], 1) if not p.startswith("-")), -1)
        first_pos = parts[first_pos_idx] if first_pos_idx >= 0 else ""
        has_opt_path = is_interp and any(p.startswith("-") and "=" in p for p in parts[1:])
        is_git_cmd = head.lower() in ("git", "git.exe") and (
            "--" in parts[1:] or any("/" in p or "\\" in p for p in parts[2:])
        )
        if head == "${_}":
            if not (first_pos and _JS_SCRIPT_EXT_RE.search(first_pos)):
                return set()
            tail = parts[first_pos_idx + 1:]
            if not in_exec_call and any(
                not t.startswith("-") and "/" not in t and "\\" not in t for t in tail
            ):
                return set()
        elif not is_git_cmd and not has_opt_path and not (
            first_pos and ("/" in first_pos or "\\" in first_pos or _JS_SCRIPT_EXT_RE.search(first_pos))
        ):
            return set()
    found: set[str] = set()
    for raw in parts:
        if raw.startswith("-") and "=" in raw:
            raw = raw.split("=", 1)[1]
        raw = re.sub(r"^(?:\$\{_\}[/\\])+", "", raw)
        arg = _normalize_rel(raw)
        if JS_PATH_TOKEN_RE.fullmatch(arg) and arg in all_set and arg != rel:
            found.add(arg)
    return found


def _resolve_js_imports(rel: str, root: Path, all_set: set[str]) -> set[str]:
    deps: set[str] = set()
    p = root / rel
    try:
        code, literals = _scan_js_code_and_strings(p.read_text(encoding="utf-8-sig"))
    except OSError:
        return deps
    parent_posix = Path(rel).parent.as_posix()

    # Resolve simple URL helper calls such as script("t-jira.mjs") where
    # the helper constructs a repository-relative template URL.
    for helper, tpl_idx in re.findall(r'const\s+(\w+)\s*=\s*\(\w+\)\s*=>\s*new\s+URL\(`__JS_STR_(\d+)__`', code):
        tpl_m = re.match(r'^([^`$]+)\$\{\w+\}', literals[int(tpl_idx)])
        if not tpl_m:
            continue
        base = tpl_m.group(1)
        for val_tok in re.findall(r'\b' + re.escape(helper) + r'\(["\']([^"\']+)["\']\)', code):
            value = _decode_js_str(val_tok, literals)
            candidate = _normalize_rel(base + value)
            if candidate in all_set and candidate != rel:
                deps.add(candidate)

    def _add_candidate(cand: str) -> None:
        cleaned = _normalize_rel(posixpath.normpath(cand))
        for ext in ("", ".mjs", ".js", ".py", ".ps1", "/index.mjs", "/index.js"):
            target = f"{cleaned}{ext}"
            if target in all_set and target != rel:
                deps.add(target)

    for m in JS_IMPORT_RE.finditer(code):
        raw_spec = next((value for value in m.groups() if value is not None), "")
        spec = _decode_js_str(raw_spec, literals)
        if not spec.startswith("."):
            continue
        joined = spec if parent_posix in ("", ".") else f"{parent_posix}/{spec}"
        _add_candidate(joined)

    url_bases: list[str] = [""]
    for m in JS_URL_RE.finditer(code):
        url_spec = _decode_js_str(m.group(1).strip(), literals).strip()
        if url_spec.startswith("."):
            joined = url_spec if parent_posix in ("", ".") else f"{parent_posix}/{url_spec}"
            norm = _normalize_rel(posixpath.normpath(joined))
        else:
            norm = _normalize_rel(url_spec)
        if norm in all_set and norm != rel:
            deps.add(norm)
        elif norm and not norm.startswith(".."):
            url_bases.append(norm.rstrip("/"))

    for m in JS_JOIN_RE.finditer(code):
        segs = [_decode_js_str(s, literals) for s in re.findall(r"""['"]([^'"]+)['"]""", m.group(1))]
        cleaned_segs = [s.strip("/\\") for s in segs if s.strip("/\\")]
        if len(cleaned_segs) >= 2:
            joined = "/".join(cleaned_segs)
            _add_candidate(joined)
            if parent_posix not in ("", "."):
                _add_candidate(f"{parent_posix}/{joined}")

    # Only exact repo-path string literals or executable command literals are
    # runtime inputs. Comments and human-readable prose/error strings that
    # mention a path are not dependencies.
    exec_str_indices = {int(m.group(1)) for m in _JS_EXEC_CALL_RE.finditer(code)}
    for idx, literal in enumerate(literals):
        value = literal.replace("\\/", "/")
        stripped = value.strip()
        if not stripped:
            continue
        path_candidate = re.sub(r"^(?:\$\{_\}[/\\])+", "", stripped)
        token = _normalize_rel(path_candidate)
        if JS_PATH_TOKEN_RE.fullmatch(token):
            for base in url_bases:
                cand = f"{base}/{token}" if base else token
                if "/" not in cand:
                    continue
                if cand in all_set and cand != rel:
                    deps.add(cand)
        deps.update(_js_command_deps(stripped, rel, all_set, in_exec_call=idx in exec_str_indices))

    return deps
