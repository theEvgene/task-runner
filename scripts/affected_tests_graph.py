"""Dependency graph extraction helpers for affected_tests (Python AST/imports & JS/ESM)."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from pathlib import Path

from affected_tests_bindings import (  # noqa: F401
    COMMAND_LITERAL_RE,
    DISPLAY_FIELDS,
    PATH_MENTION_RE,
    PLAIN_REPO_PATH_RE,
    REPO_ANCHOR_NAMES,
    _ADVISORY_ASSIGNMENTS,
    _advisory_string_ids,
    _const_int,
    _const_str,
    _display_strings,
    _eval_repo_path,
    _is_path_file_expr,
    _match_leaf,
    _normalize_rel,
    _py_module_bindings,
    _resolve_py_imports,
)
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
JS_URL_RE = re.compile(
    r"""new\s+URL\(\s*['"]([^'"]+)['"](?P<module_base>\s*,\s*import\.meta\.url\s*,?\s*\))?"""
)


def _posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _index_repo_files(root: Path, virtual_files: list[str] | None = None) -> tuple[dict[str, str], dict[str, list[str]], list[str], set[str]]:
    """Return (module_name_to_relpath, leaf_map, all_sorted_files, disk_files_set)."""
    disk_files: set[str] = set()
    for base_name in ("scripts", "tests", "docs", "skills", "evals/fleet"):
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
    r"(?:^|[^A-Za-z0-9_])(?:"
    r"(?:guide|help|hint|summary|description|message)\s*:\s*"
    r"|Error\s*\(\s*"
    r"|console\.[A-Za-z0-9_]+\s*\(\s*"
    r"|throw\s+"
    r"|reject\s*\(\s*"
    r")$"
)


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
        if url_spec.startswith(".") or (m["module_base"] and not url_spec.startswith("/")):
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
