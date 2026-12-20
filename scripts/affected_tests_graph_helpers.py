"""JS fixture-copy and relative-path helpers for affected_tests_graph."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

JS_FIXTURE_COPY_RE = re.compile(
    r"""\bfor\s*\(\s*const\s+(\w+)\s+of\s*\[([^\]]*)\]\s*\)\s*\{[\s\S]{0,400}?\bcpSync\s*\(\s*join\s*\(\s*repoRoot\s*,\s*\1\s*\)""",
    re.S,
)
JS_CHILD_PROCESS_PREFIX_RE = re.compile(
    r"\b(?:exec|execSync|execFile|execFileSync|spawn|spawnSync)\s*\(\s*$"
)
_JS_INERT_COPY_CALLS = frozenset({"cpSync", "dirname", "join", "mkdirSync", "resolve"})


def _normalize_rel(raw: str) -> str:
    cleaned = (raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _js_matching_brace(code: str, open_index: int) -> int:
    depth = 0
    i, n = open_index, len(code)
    while i < n:
        ch = code[i]
        if ch in "'\"`":
            quote = ch
            i += 1
            while i < n:
                if code[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if code[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _fixture_copy_spans(code: str) -> list[tuple[int, int]]:
    """Return copy-list spans only when the loop body is verified inert."""
    spans: list[tuple[int, int]] = []
    for match in JS_FIXTURE_COPY_RE.finditer(code):
        brace = code.find("{", match.start(), match.end())
        if brace < 0:
            continue
        close = _js_matching_brace(code, brace)
        if close < 0:
            continue
        body = code[brace + 1 : close]
        calls = set(re.findall(r"\b([A-Za-z_$][\w$]*)\s*\(", body))
        if calls <= _JS_INERT_COPY_CALLS:
            spans.append(match.span(2))
    return spans


def _path_variants(value: str) -> list[str]:
    token = _normalize_rel(value)
    if "/" not in token:
        return []
    variants: list[str] = []
    for base in (token, posixpath.normpath(token)):
        if not base or base == ".":
            continue
        if base not in variants:
            variants.append(base)
        stripped = base
        while stripped.startswith("../"):
            stripped = stripped[3:]
            if stripped and stripped not in variants:
                variants.append(stripped)
    return variants


def _match_repo_path(raw: str, all_set: set[str], rel: str) -> str | None:
    for token in _path_variants(raw):
        for candidate in (token, f"scripts/{token}", f"docs/{token}"):
            if candidate in all_set:
                return None if candidate == rel else candidate
    return None


def _pair_same_stem(
    files: list[str],
    all_set: set[str],
    forward: dict[str, set[str]],
    reverse: dict[str, set[str]],
) -> None:
    """Pair each module with a focused same-stem test when present.

    A newly added module is selected even if its test reaches it indirectly.
    """
    for rel in files:
        parts = rel.split("/")
        if parts[0] != "scripts" or not rel.endswith((".py", ".mjs", ".js")):
            continue
        if len(parts) == 3:
            area, stem = parts[1], Path(parts[2]).stem
            candidates = [(f"tests/{area}", stem)]
        elif len(parts) == 2:
            stem = Path(parts[1]).stem
            # Root scripts pair only with an identically named test area.
            candidates = [(f"tests/{stem}", stem)]
        else:
            continue
        for test_area, stem in candidates:
            for variant in {stem, stem.replace("_", "-")}:
                for test in (f"{test_area}/test_{variant}.py", f"{test_area}/{variant}.test.mjs"):
                    if test in all_set and rel not in forward.get(test, set()):
                        forward.setdefault(test, set()).add(rel)
                        reverse[rel].add(test)
