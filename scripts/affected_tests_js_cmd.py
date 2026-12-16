"""JS command-literal dependency extraction for affected_tests."""

from __future__ import annotations

import re

from affected_tests_js_lex import (
    _JS_CMD_HEAD_RE,
    _JS_GIT_SUBCOMMANDS,
    _JS_SCRIPT_EXT_RE,
    _bracket_body,
    _first_call_arg,
    _has_prose_tokens,
    _in_scope,
    _inside_nested_fn,
    _preceded_by_branch,
    _split_top_level_commas,
    _split_unquoted_subcmds,
)

_SHELL_EXE_RE = re.compile(
    r"^(?:sh|bash|zsh|dash|ash|cmd|powershell|pwsh)(?:\.exe)?$", re.IGNORECASE
)


def _is_shell_exe(exe: str) -> bool:
    base = exe.strip().replace("\\", "/").rsplit("/", 1)[-1]
    return bool(_SHELL_EXE_RE.match(base))


def _is_shell_cmd_flag(flag: str) -> bool:
    f = flag.strip().lower()
    if f in ("-c", "/c", "-command"):
        return True
    return f.startswith("-") and not f.startswith("--") and f.endswith("c") and f[1:].isalpha()


def _cp_receivers(code: str, literals: list[str]) -> set[str]:
    receivers: set[str] = set()
    for name, str_idx in re.findall(
        r'\bimport\s+(?:\*\s+as\s+)?(\w+)\s+from\s+[\'"`]__JS_STR_(\d+)__[\'"`]', code
    ):
        if literals[int(str_idx)] in ("child_process", "node:child_process"):
            receivers.add(name)
    for name, str_idx in re.findall(
        r'\b(?:const|let|var)\s+(\w+)\s*=\s*require\s*\(\s*[\'"`]__JS_STR_(\d+)__[\'"`]\s*\)', code
    ):
        if literals[int(str_idx)] in ("child_process", "node:child_process"):
            receivers.add(name)
    return receivers


_CP_EXEC_EXPORTS = frozenset(
    {"exec", "execSync", "execFile", "execFileSync", "spawn", "spawnSync"}
)


def _cp_aliases(code: str, literals: list[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for body, str_idx in re.findall(
        r'\bimport\s*\{([^}]*)\}\s*from\s*[\'"`]__JS_STR_(\d+)__[\'"`]', code
    ):
        if literals[int(str_idx)] not in ("child_process", "node:child_process"):
            continue
        for orig, alias in re.findall(r'\b(\w+)\s+as\s+(\w+)\b', body):
            if orig in _CP_EXEC_EXPORTS:
                aliases[alias] = orig
    for body, str_idx in re.findall(
        r'\b(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\s*\(\s*[\'"`]__JS_STR_(\d+)__[\'"`]\s*\)',
        code,
    ):
        if literals[int(str_idx)] not in ("child_process", "node:child_process"):
            continue
        for orig, alias in re.findall(r'\b(\w+)\s*:\s*(\w+)\b', body):
            if orig in _CP_EXEC_EXPORTS:
                aliases[alias] = orig
    return aliases


def collect_js_exec_str_indices(
    code: str, literals: list[str], cmd_shell_indices: set[int] | None = None
) -> set[int]:
    """Find exec/spawn command literals."""
    cp_names = _cp_receivers(code, literals)
    cp_aliases = _cp_aliases(code, literals)
    cp_str_indices = [
        str(i) for i, lit in enumerate(literals) if lit in ("child_process", "node:child_process")
    ]
    exec_alts = [r'\b(?:execSync|execFileSync|execFile|spawnSync|spawn)\b']
    if cp_aliases:
        alias_alt = "|".join(re.escape(n) for n in sorted(cp_aliases))
        exec_alts.append(rf'\b(?:{alias_alt})\b')
    if cp_names:
        cp_alt = "|".join(re.escape(n) for n in sorted(cp_names))
        exec_alts.append(rf'\b(?:{cp_alt})\s*\.\s*exec\b')
    if cp_str_indices:
        idx_alt = "|".join(cp_str_indices)
        exec_alts.append(rf'\brequire\s*\(\s*[\'"`]__JS_STR_(?:{idx_alt})__[\'"`]\s*\)\s*\.\s*exec\b')
    exec_alts.append(r'\bexec\b')
    exec_fn_re = "(?:" + "|".join(exec_alts) + ")"

    def _valid_exec(m: re.Match[str]) -> bool:
        tok = m.group(0)
        if tok.startswith("exec") and not tok.startswith(("execSync", "execFile")):
            return not code[:m.start()].rstrip().endswith(".")
        if cp_aliases and tok.split("(", 1)[0].strip() in cp_aliases:
            return not code[:m.start()].rstrip().endswith(".")
        return True

    exec_str_indices = {
        int(m.group(1))
        for m in re.finditer(exec_fn_re + r'\s*\(\s*(?:\(\s*)*[\'"`]__JS_STR_(\d+)__[\'"`]', code)
        if _valid_exec(m)
    }

    int_decls = [
        (m.start(), m.end(), m.group(1), int(m.group(2)) if len(m.group(2)) <= 9 else None)
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*(\d+)(?=\s*(?:;|,|\r|\n|\)|$))',
            code,
        )
    ]
    bare_decls = [
        (m.start(), m.group(1))
        for m in re.finditer(r'\b(?:let|var)\s+(\w+)\s*(?:;|,)', code)
    ]
    str_decls = [
        (m.start(), m.group(1), int(m.group(2)), bool(re.match(r"\s*(?:const|let|var)\s", m.group(0))))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*[\'"`]__JS_STR_(\d+)__[\'"`]',
            code,
        )
    ]
    _tern_re = re.compile(
        r'\?\s*(?:\(\s*)*(?:[\'"`]__JS_STR_(\d+)__[\'"`]|(\w+))\s*(?:\)\s*)*:\s*(?:\(\s*)*(?:[\'"`]__JS_STR_(\d+)__[\'"`]|(\w+))'
    )
    ternary_decls = [
        (m.start(), m.group(1), _tern_re.search(m.group(0)))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)[^;]*?' + _tern_re.pattern,
            code,
        )
    ]
    arr_decls = [
        (m.start(), m.group(1), _bracket_body(code, m.end() - 1))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*\[',
            code,
        )
    ]
    alias_decls = [
        (m.start(), m.group(1), m.group(2))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*(\w+)\s*(?:;|,|\n|$)',
            code,
        )
        if m.group(2) not in ("true", "false", "null", "undefined", "this", "new", "await")
    ]
    for_var_decls = [
        (m.start(), m.group(1), m.group(2))
        for m in re.finditer(r'\bfor\s*\(\s*(?:const|let|var)\s+(\w+)\s+of\s+(\w+)\s*\)', code)
    ]
    for_arr_decls = [
        (m.start(), m.group(1), _bracket_body(code, m.end() - 1))
        for m in re.finditer(r'\bfor\s*\(\s*(?:const|let|var)\s+(\w+)\s+of\s+\[', code)
    ]

    def _resolve_var(
        var_name: str, use_pos: int, elem_idx: int | None = None, seen: frozenset[str] = frozenset()
    ) -> None:
        if var_name in seen:
            return
        next_seen = seen | {var_name}
        best_pos = -1
        best_kind = ""
        best_val: object = None
        if elem_idx is None:
            for pos, name, sidx, is_decl in str_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    if not is_decl and _preceded_by_branch(code, pos):
                        continue
                    best_pos, best_kind, best_val = pos, "str", sidx
            for pos, name, pair in ternary_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "pair", pair
            for pos, name, body in for_arr_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "arr", body
            for pos, name, iter_var in for_var_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "iter", iter_var
        guarded = []
        for pos, name, target in alias_decls:
            if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                if _preceded_by_branch(code, pos):
                    guarded.append((pos, target))
                    continue
                best_pos, best_kind, best_val = pos, "alias", target
        for pos, name, body in arr_decls:
            if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                best_pos, best_kind, best_val = pos, "arr", body
        for pos, target in guarded:
            if pos > best_pos:
                _resolve_var(target, pos, elem_idx, next_seen)
        if best_kind == "alias":
            _resolve_var(str(best_val), best_pos, elem_idx, next_seen)
            return
        if best_kind == "str":
            exec_str_indices.add(int(best_val))
            for pos, name, sidx, is_decl in str_decls:
                if (
                    not is_decl
                    and name == var_name
                    and best_pos < pos < use_pos
                    and (
                        not _in_scope(code, pos, use_pos)
                        or _preceded_by_branch(code, pos)
                    )
                    and not _inside_nested_fn(code, best_pos, pos)
                ):
                    exec_str_indices.add(sidx)
        elif best_kind == "pair" and isinstance(best_val, re.Match):
            _resolve_ternary(best_val, best_pos, next_seen)
        elif best_kind == "" and elem_idx is None:
            bare_pos = -1
            for pos, name in bare_decls:
                if name == var_name and pos > bare_pos and _in_scope(code, pos, use_pos):
                    bare_pos = pos
            if bare_pos >= 0:
                for pos, name, sidx, is_decl in str_decls:
                    if (
                        not is_decl
                        and name == var_name
                        and bare_pos < pos < use_pos
                        and not _inside_nested_fn(code, bare_pos, pos)
                    ):
                        exec_str_indices.add(sidx)
            elif code[:use_pos].count("{") > code[:use_pos].count("}"):
                for pos, name, sidx, is_decl in str_decls:
                    if is_decl and name == var_name and pos > use_pos and code[:pos].count("{") == code[:pos].count("}"):
                        exec_str_indices.add(sidx)
                        break
        elif best_kind == "iter":
            _resolve_var(str(best_val), best_pos, None)
        elif best_kind == "arr":
            elems = _split_top_level_commas(str(best_val))
            targets = elems if elem_idx is None else ([elems[elem_idx]] if 0 <= elem_idx < len(elems) else [])
            for elem in targets:
                for str_idx in re.findall(r'[\'"`]__JS_STR_(\d+)__[\'"`]', elem):
                    exec_str_indices.add(int(str_idx))
                if re.fullmatch(r'\w+', elem):
                    _resolve_var(elem, best_pos, None, next_seen)

    def _resolve_int_idx(idx_tok: str, use_pos: int) -> int | None:
        if idx_tok.isdigit():
            return int(idx_tok) if len(idx_tok) <= 9 else None
        best_p = -1
        best_end = -1
        best_v: int | None = None
        for pos, end, name, val in int_decls:
            if name == idx_tok and pos > best_p and _in_scope(code, pos, use_pos):
                best_p, best_end, best_v = pos, end, (None if _preceded_by_branch(code, pos) else val)
        if best_v is not None and re.search(
            rf'(?:(?<![.\w$]){re.escape(idx_tok)}\s*(?:\+\+|--|[+\-*/%&|^]?=(?!=))|(?:\+\+|--)\s*{re.escape(idx_tok)}\b)',
            code[best_end:use_pos],
        ):
            return None
        return best_v

    def _resolve_ternary(
        m_tern: re.Match[str], use_pos: int, seen: frozenset[str] = frozenset()
    ) -> None:
        if m_tern.group(1) is not None:
            exec_str_indices.add(int(m_tern.group(1)))
        elif m_tern.group(2) is not None:
            _resolve_var(m_tern.group(2), use_pos, None, seen)
        if m_tern.group(3) is not None:
            exec_str_indices.add(int(m_tern.group(3)))
        elif m_tern.group(4) is not None:
            _resolve_var(m_tern.group(4), use_pos, None, seen)

    def _resolve_cmd_expr(expr: str, use_pos: int) -> None:
        expr = expr.strip()
        m_str = re.match(r'^(?:\(\s*)*[\'"`]__JS_STR_(\d+)__[\'"`]', expr)
        m_tern = _tern_re.search(expr)
        if m_str and not m_tern:
            exec_str_indices.add(int(m_str.group(1)))
            return
        if m_tern:
            _resolve_ternary(m_tern, use_pos)
            return
        m_var = re.fullmatch(
            r'(?:\(\s*)*(\w+)\s*(?:\)\s*)*(?:\.\s*(?:trim|trimStart|trimEnd|toString)\s*\(\s*\)\s*)*',
            expr,
        )
        if m_var:
            _resolve_var(m_var.group(1), use_pos, None)
            return
        m_idx = re.fullmatch(
            r'(?:\(\s*)*(\w+)\s*\[\s*([^\]]+)\s*\]\s*(?:\)\s*)*(?:\.\s*(?:trim|trimStart|trimEnd|toString)\s*\(\s*\)\s*)*',
            expr,
        )
        if m_idx:
            idx_expr = m_idx.group(2).strip()
            idx = _resolve_int_idx(idx_expr, use_pos) if re.fullmatch(r'\w+', idx_expr) else None
            _resolve_var(m_idx.group(1), use_pos, idx)

    def _scan_shell_args(args_body: str, call_pos: int, is_cmd_exe: bool = False) -> None:
        before = set(exec_str_indices) if (is_cmd_exe and cmd_shell_indices is not None) else None
        arg_elems = _split_top_level_commas(args_body)
        for idx_a in range(len(arg_elems) - 1):
            m_flag = re.fullmatch(r'[\'"`]__JS_STR_(\d+)__[\'"`]', arg_elems[idx_a])
            if not (m_flag and _is_shell_cmd_flag(literals[int(m_flag.group(1))])):
                continue
            _resolve_cmd_expr(arg_elems[idx_a + 1], call_pos)
        if before is not None and cmd_shell_indices is not None:
            cmd_shell_indices.update(exec_str_indices - before)

    spawn_alts = [r'\b(?:execFileSync|execFile|spawnSync|spawn)\b']
    spawn_aliases = sorted(
        a for a, orig in cp_aliases.items() if orig in ("execFileSync", "execFile", "spawnSync", "spawn")
    )
    if spawn_aliases:
        spawn_alts.append(r'\b(?:' + "|".join(re.escape(a) for a in spawn_aliases) + r')\b')
    spawn_fn_re = "(?:" + "|".join(spawn_alts) + ")"

    def _resolve_str_val(var_name: str, use_pos: int, seen: frozenset[str] = frozenset()) -> str:
        if var_name in seen:
            return ""
        best_p = -1
        best_kind = ""
        best_val = ""
        for pos, name, sidx, _is_decl in str_decls:
            if name == var_name and pos > best_p and _in_scope(code, pos, use_pos):
                best_p, best_kind, best_val = pos, "str", literals[sidx]
        for pos, name, target in alias_decls:
            if name == var_name and pos > best_p and _in_scope(code, pos, use_pos):
                best_p, best_kind, best_val = pos, "alias", target
        if best_kind == "alias":
            return _resolve_str_val(best_val, best_p, seen | {var_name})
        return best_val

    for m in re.finditer(
        spawn_fn_re + r'\s*\(\s*(?:[\'"`]__JS_STR_(\d+)__[\'"`]|(\w+))\s*,\s*(\[|\w+)',
        code,
    ):
        if spawn_aliases and m.group(0).split("(", 1)[0].strip() in spawn_aliases:
            if code[:m.start()].rstrip().endswith("."):
                continue
        exe_str_idx, exe_var, second_arg = m.group(1), m.group(2), m.group(3)
        exe_val = ""
        if exe_str_idx is not None:
            exe_val = literals[int(exe_str_idx)]
        elif exe_var is not None:
            exe_val = _resolve_str_val(exe_var, m.start())
        if not _is_shell_exe(exe_val):
            continue
        is_cmd = exe_val.strip().lower().replace("\\", "/").rsplit("/", 1)[-1] in ("cmd", "cmd.exe")
        if second_arg == "[":
            _scan_shell_args(_bracket_body(code, m.end() - 1), m.start(), is_cmd_exe=is_cmd)
        else:
            best_p = -1
            best_body = ""
            for pos, name, body in arr_decls:
                if name == second_arg and pos > best_p and _in_scope(code, pos, m.start()):
                    best_p, best_body = pos, body
            if best_p >= 0:
                _scan_shell_args(best_body, best_p, is_cmd_exe=is_cmd)
    for m in re.finditer(exec_fn_re + r'\s*\(', code):
        if _valid_exec(m):
            _resolve_cmd_expr(_first_call_arg(code, m.end() - 1), m.start())
    return exec_str_indices


def js_command_deps(
    stripped: str,
    rel: str,
    all_set: set[str],
    normalize_rel,
    path_token_re: re.Pattern[str],
    in_exec_call: bool = False,
    strip_hash_comments: bool = True,
) -> set[str]:
    """Extract command dependencies."""
    cmd_text = stripped
    if in_exec_call:
        subcmds = _split_unquoted_subcmds(cmd_text, strip_hash_comments=strip_hash_comments)
        if not subcmds:
            return set()
        if len(subcmds) == 1:
            cmd_text = subcmds[0]
        else:
            found_all: set[str] = set()
            for sub in subcmds:
                found_all.update(
                    js_command_deps(
                        sub,
                        rel,
                        all_set,
                        normalize_rel,
                        path_token_re,
                        in_exec_call=True,
                        strip_hash_comments=strip_hash_comments,
                    )
                )
            return found_all
    parts = [
        m.group(1) or m.group(2) or m.group(3)
        for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'|([^\s"\';|&()<>]+)', cmd_text)
    ]
    parts = [t for t in parts if t]
    if not parts:
        return set()
    head = parts[0]
    unquoted = re.sub(r'"[^"]*"|\'[^\']*\'', " ", cmd_text)
    has_cmd_sub = bool(re.search(r'\$\(|`', re.sub(r"'[^']*'", " ", cmd_text)))
    if head.lower() in ("echo", "printf", "write-output", "write-host") and not any(
        op in unquoted for op in ("&", ";", "|", "<", "\n")
    ):
        found_sub: set[str] = set()
        if in_exec_call and has_cmd_sub:
            for sub_a, sub_b in re.findall(r'\$\(([^)]+)\)|`([^`]+)`', re.sub(r"'[^']*'", " ", cmd_text)):
                found_sub.update(
                    js_command_deps(
                        sub_a or sub_b,
                        rel,
                        all_set,
                        normalize_rel,
                        path_token_re,
                        in_exec_call=True,
                    )
                )
        return found_sub
    head_norm = normalize_rel(re.sub(r"^(?:\$\{_\}[/\\])+", "", head))
    is_direct_script = bool(_JS_SCRIPT_EXT_RE.search(head_norm)) and head_norm in all_set
    if not in_exec_call:
        if is_direct_script:
            if _has_prose_tokens(parts[1:]):
                return set()
        else:
            is_interp = bool(_JS_CMD_HEAD_RE.match(head))
            if not (is_interp or head == "${_}"):
                return set()
            first_pos_idx = next((idx for idx, p in enumerate(parts[1:], 1) if not p.startswith("-")), -1)
            first_pos = parts[first_pos_idx] if first_pos_idx >= 0 else ""
            has_opt_path = is_interp and any(p.startswith("-") and "=" in p for p in parts[1:])
            is_git_cmd = (
                head.lower() in ("git", "git.exe")
                and first_pos in _JS_GIT_SUBCOMMANDS
                and ("--" in parts[1:] or any("/" in p or "\\" in p for p in parts[first_pos_idx + 1:]))
            )
            is_py_mod = (
                head.lower() in ("python", "python.exe", "python3", "python3.exe", "py", "py.exe")
                and "-m" in parts[1:]
                and first_pos_idx >= 0
                and any("/" in p or "\\" in p for p in parts[first_pos_idx + 1:])
            )
            if head == "${_}":
                if not (first_pos and _JS_SCRIPT_EXT_RE.search(first_pos)):
                    return set()
                if _has_prose_tokens(parts[first_pos_idx + 1:]):
                    return set()
            elif is_py_mod or is_git_cmd:
                if _has_prose_tokens(parts[first_pos_idx + 1:]):
                    return set()
            elif has_opt_path:
                if _has_prose_tokens(parts[1:]):
                    return set()
            else:
                if not (
                    first_pos and ("/" in first_pos or "\\" in first_pos or _JS_SCRIPT_EXT_RE.search(first_pos))
                ):
                    return set()
                if _has_prose_tokens(parts[first_pos_idx + 1:]):
                    return set()
    found: set[str] = set()
    if in_exec_call and _is_shell_exe(head):
        for i_p in range(1, len(parts) - 1):
            if _is_shell_cmd_flag(parts[i_p]) and any(c.isspace() for c in parts[i_p + 1]):
                found.update(
                    js_command_deps(
                        parts[i_p + 1],
                        rel,
                        all_set,
                        normalize_rel,
                        path_token_re,
                        in_exec_call=True,
                        strip_hash_comments=head.lower() not in ("cmd", "cmd.exe"),
                    )
                )
    for raw in parts:
        if in_exec_call and ("$(" in raw or "`" in raw):
            for sub_a, sub_b in re.findall(r'\$\(([^)]+)\)|`([^`]+)`', raw):
                found.update(
                    js_command_deps(
                        sub_a or sub_b,
                        rel,
                        all_set,
                        normalize_rel,
                        path_token_re,
                        in_exec_call=True,
                    )
                )
        if raw.startswith("-") and "=" in raw:
            raw = raw.split("=", 1)[1]
        raw = re.sub(r"^(?:\$\{_\}[/\\])+", "", raw)
        arg = normalize_rel(raw)
        if path_token_re.fullmatch(arg) and arg in all_set and arg != rel:
            found.add(arg)
    return found
