"""Dependency graph extraction helpers for affected_tests (Python AST/imports & JS/ESM)."""

from __future__ import annotations

import ast
import posixpath
import re
from collections import defaultdict
from pathlib import Path

from affected_tests_graph_helpers import (
    JS_CHILD_PROCESS_PREFIX_RE,
    JS_FIXTURE_COPY_RE,
    _fixture_copy_spans,
    _match_repo_path,
)

JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+[^'"]*?from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|import\(\s*['"]([^'"]+)['"]\s*\)|\bimport\s*['"]([^'"]+)['"]"""
)
JS_JOIN_RE = re.compile(r"""\b(?:join|resolve)\s*\(((?:[^()]|\([^)]*\)){1,500})\)""", re.S)
JS_URL_RE = re.compile(r"""new\s+URL\(\s*['"]([^'"]+)['"]""", re.S)
PATH_MENTION_RE = re.compile(r"""['"]([A-Za-z0-9_./-]+\.(?:py|mjs|js|ps1|md|json|sh))['"]""")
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
    r"^(?:&\s|"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:env\s+(?:-\S+\s+|[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)?"
    r"(?:(?:python[\d.]*(?:\.exe)?|py(?:\.exe)?|node(?:\.exe)?|powershell(?:\.exe)?|pwsh|cmd(?:\.exe)?|"
    r"bash|sh|cat|type|Get-Content)\s|(?:scripts|skills)/[\w./-]+\.(?:py|mjs|js|ps1|sh)(?:\s|$)))"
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
    for top in (".husky/pre-commit", "package.json", "AGENTS.md"):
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


_ADVISORY_ASSIGNMENTS = {
    # Serialized help/workflow metadata names other tools without reading them.
    "scripts/t_lan/workflows.py": frozenset({"BOUNDARY_RULES", "INVOCATION_SPEC"}),
    "scripts/t_git/spec.py": frozenset({"INVOCATION_SPEC"}),
    "scripts/t_gitlab/workflows.py": frozenset({"INVOCATION_SPEC", "BRANCH_PUSH_COMMAND"}),
    # epic_read sends WORKER_SCRIPT as a remote command argument; it does not
    # read the local epic_batch.py bytes.
    "scripts/epic_read.py": frozenset({"WORKER_SCRIPT"}),
}


def _advisory_string_ids(rel: str, tree: ast.Module) -> set[int]:
    """Literal routing guidance is output metadata, not a runtime file input.

    Limit exclusions to verified metadata sites. An import, file read or
    subprocess argument elsewhere in the same source remains a dependency.
    """
    ignored: set[int] = set()
    advisory_names = _ADVISORY_ASSIGNMENTS.get(rel)
    if advisory_names:
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign):
                targets, value = [stmt.target], stmt.value
            else:
                continue
            if any(isinstance(target, ast.Name) and target.id in advisory_names
                   for target in targets):
                ignored.update(id(node) for node in ast.walk(value)
                               if _const_str(node) is not None)
    elif rel == "scripts/t_lan/packing.py":
        # TLanError.hint is redacted and serialized, not dispatched.
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "TLanError"):
                ignored.update(id(keyword.value) for keyword in node.keywords
                               if keyword.arg == "hint" and _const_str(keyword.value) is not None)
    return ignored


def _strip_js_comments(src: str) -> str:
    """Blank comments; keep strings/regex."""
    s = src; o,i,n,ok = [], 0, len(s), True
    k = " await case default delete do else extends in instanceof new of return throw typeof void yield "
    while i < n:
        ch = s[i]
        if ch in "'\"`":
            q = ch; o.append(ch); i += 1
            while i < n:
                c = s[i]; o.append(c)
                if c == "\\" and i+1 < n:
                    o.append(s[i+1]); i += 2; continue
                i += 1
                if c == q: break
            ok = False; continue
        if s[i:i+2] == "//":
            while i < n and s[i] not in "\r\n":
                o.append(" "); i += 1
            continue
        if s[i:i+2] == "/*":
            o.append("  "); i += 2
            while i < n:
                if s[i] == "*" and s[i+1:i+2] == "/":
                    o.append("  "); i += 2; break
                o.append("\n" if s[i] in "\r\n" else " "); i += 1
            continue
        if ch == "/" and ok and (m := re.match(r"/(?:\\.|\[(?:\\.|[^\]\\\r\n])*\]|[^/\\\r\n])+/", s[i:])):
            # Blank the regex body while preserving offsets so the literal
            # lexer cannot mistake quotes inside it for string delimiters.
            o.append(" " * len(m[0])); i += len(m[0]); ok = False; continue
        if ch.isalpha() or ch in "_$":
            w = re.match(r"[\w$]+", s[i:])[0]
            o.append(w); i += len(w)
            ok = f" {w} " in k; continue
        o.append(ch); i += 1
        if ch.isspace(): continue
        ok = not (ch in ")]." or ch.isdigit())
        if ch in "+-" and s[i:i+1] == ch:
            o.append(ch); i += 1; ok = False
    return "".join(o)


def _js_string_literals(code: str) -> list[tuple[int, str, bool]]:
    """Return (start, value, is_template) for each literal in comment-free code."""
    literals: list[tuple[int, str, bool]] = []
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if ch not in "'\"`":
            i += 1
            continue
        start, quote = i, ch
        i += 1
        buf: list[str] = []
        while i < n:
            cur = code[i]
            if cur == "\\" and i + 1 < n:
                buf.append(cur)
                buf.append(code[i + 1])
                i += 2
                continue
            if cur == quote:
                i += 1
                break
            buf.append(cur)
            i += 1
        value = "".join(buf).replace("\\/", "/")
        literals.append((start, value, quote == "`"))
    return literals


_JS_DISPLAY_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:guide|help|hint|summary|description|message)\s*:\s*$"
)



def _py_module_bindings(
    rel: str,
    root: Path,
    mod_map: dict[str, str],
    leaf_map: dict[str, list[str]],
    cache: dict[str, dict[str, str]] | None = None,
    _visiting: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Top-level names a Python module aliases to other repo modules."""
    if cache is not None and rel in cache:
        return cache[rel]
    bindings: dict[str, str] = {}
    if rel in _visiting:
        return bindings
    try:
        src = (root / rel).read_text(encoding="utf-8-sig")
        tree = ast.parse(src, filename=rel)
    except (OSError, SyntaxError):
        if cache is not None:
            cache[rel] = bindings
        return bindings
    pkg_parts = rel.split("/")[:-1]

    def repo_target(spec: str, leaf: str | None = None) -> str | None:
        cands = [f"{spec}.{leaf}"] if spec and leaf else []
        if spec:
            cands.append(spec)
        for cand in cands:
            target = mod_map.get(cand)
            if target and target != rel:
                return target
        name = (leaf or spec).split(".")[0]
        hits = _match_leaf(name, rel, src, leaf_map)
        return hits[0] if len(hits) == 1 and hits[0] != rel else None

    nested_visiting = _visiting | {rel}
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                target = None
                for prefix in (alias.name, alias.name.split(".")[0]):
                    if prefix in mod_map and mod_map[prefix] != rel:
                        target = mod_map[prefix]
                        break
                if target is None:
                    target = repo_target("", alias.name)
                if target:
                    bindings[alias.asname or alias.name.split(".")[0]] = target
        elif isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            if stmt.level > 0:
                anchor = pkg_parts[: len(pkg_parts) - (stmt.level - 1)]
                if anchor and anchor[0] in ("scripts", "tests", "skills"):
                    anchor = anchor[1:]
                base = ".".join([*anchor, mod]).strip(".")
            else:
                base = mod
            base_rel = repo_target(base) if base else None
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                target = mod_map.get(f"{base}.{alias.name}") if base else None
                if not target and base_rel and base_rel != rel and base_rel not in nested_visiting:
                    nested = _py_module_bindings(
                        base_rel, root, mod_map, leaf_map, cache, nested_visiting)
                    target = nested.get(alias.name)
                if not target:
                    target = base_rel
                if target and target != rel:
                    bindings[alias.asname or alias.name] = target
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings.pop(node.name, None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings.pop(node.id, None)
    if cache is not None:
        cache[rel] = bindings
    return bindings


def _resolve_py_imports(
    rel: str,
    root: Path,
    mod_map: dict[str, str],
    leaf_map: dict[str, list[str]],
    all_set: set[str],
    *,
    bindings_cache: dict[str, dict[str, str]] | None = None,
    direct_hubs: set[str] | None = None,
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
                    base_candidates = [".".join([*anchor, mod]).strip(".")]
                    candidates = list(base_candidates)
                    for alias in node.names:
                        candidates.append(".".join([*anchor, *(mod.split(".") if mod else []), alias.name]).strip("."))
                else:
                    base_candidates = [mod] if mod else []
                    candidates = [mod] + [f"{mod}.{alias.name}" for alias in node.names if mod]
                base_rel = mod_map.get(base_candidates[0]) if base_candidates else None
                if base_rel and base_rel != rel and not any(alias.name == "*" for alias in node.names):
                    bindings = _py_module_bindings(base_rel, root, mod_map, leaf_map, bindings_cache)
                    targets = [bindings.get(alias.name) for alias in node.names]
                    if bindings and all(targets):
                        deps.update(target for target in targets if target != rel)
                        if direct_hubs is not None:
                            direct_hubs.add(base_rel)
                        continue
                hit = False
                for cand in candidates:
                    if cand in mod_map:
                        deps.add(mod_map[cand])
                        hit = True
                if not hit and node.level == 0 and mod:
                    deps.update(_match_leaf(mod.split(".")[0], rel, src, leaf_map))

        if not rel.startswith(("scripts/affected_tests", "tests/affected_tests/")):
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
                        match = _match_repo_path(raw, all_set, rel)
                        if match:
                            deps.add(match)
    return deps


def _resolve_js_imports(rel: str, root: Path, all_set: set[str]) -> set[str]:
    deps: set[str] = set()
    p = root / rel
    try:
        src = p.read_text(encoding="utf-8-sig")
    except OSError:
        return deps
    code = _strip_js_comments(src)
    fixture_lists = _fixture_copy_spans(code)
    parent_posix = Path(rel).parent.as_posix()

    # Resolve simple URL helper calls such as script("t-jira.mjs") where
    # the helper constructs a repository-relative template URL.
    for helper, base in re.findall(r'const\s+(\w+)\s*=\s*\(\w+\)\s*=>\s*new\s+URL\(`([^`$]+)\$\{\w+\}`', code):
        for value in re.findall(r'\b' + re.escape(helper) + r'\(["\']([^"\']+)["\']\)', code):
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
        spec = next((value for value in m.groups() if value is not None), "")
        if not spec.startswith("."):
            continue
        joined = spec if parent_posix in ("", ".") else f"{parent_posix}/{spec}"
        _add_candidate(joined)

    url_bases: list[str] = [""]
    for m in JS_URL_RE.finditer(code):
        url_spec = m.group(1).strip()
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
        segs = re.findall(r"""['"]([^'"]+)['"]""", m.group(1))
        cleaned_segs = [s.strip("/\\") for s in segs if s.strip("/\\")]
        if len(cleaned_segs) >= 2:
            joined = "/".join(cleaned_segs)
            _add_candidate(joined)
            if parent_posix not in ("", "."):
                _add_candidate(f"{parent_posix}/{joined}")

    for start, value, is_template in _js_string_literals(code):
        if any(lo <= start < hi for lo, hi in fixture_lists):
            continue
        prefix = code[max(0, start - 96):start]
        if _JS_DISPLAY_PREFIX_RE.search(prefix):
            continue
        token = _normalize_rel(value)
        match = _match_repo_path(value, all_set, rel)
        if match:
            deps.add(match)
        is_command = bool(
            COMMAND_LITERAL_RE.match(value.lstrip())
            or JS_CHILD_PROCESS_PREFIX_RE.search(prefix)
        )
        if is_command or (is_template and "${" in value):
            for found in PLAIN_REPO_PATH_RE.findall(value):
                plain = _normalize_rel(found.replace("\\/", "/"))
                if plain in all_set and plain != rel:
                    deps.add(plain)
        for base in url_bases:
            if not base or not token:
                continue
            cand = f"{base}/{token}"
            if "/" in cand and cand in all_set and cand != rel:
                deps.add(cand)

    return deps
