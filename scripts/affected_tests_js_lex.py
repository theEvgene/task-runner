"""Minimal JS lexical scanner for dependency extraction (comments, regexes, strings)."""
import re

_JS_REGEX_PREV_KEYWORDS = {
    "return", "case", "throw", "in", "typeof", "void",
    "delete", "new", "else", "do", "yield", "await",
}
_JS_REGEX_CONDITION_KEYWORDS = {"if", "while", "for", "with"}
_JS_REGEX_PREV_CHARS = set("=(,[{:;!?&|^~+-*%/<>")
_JS_STR_TOKEN_RE = re.compile(r"^__JS_STR_(\d+)__$")


def _prev_ident(code_out: list[str], idx: int) -> str:
    j = idx
    while j >= 0 and code_out[j].isspace():
        j -= 1
    if j < 0 or not (code_out[j].isalnum() or code_out[j] in ("_", "$")):
        return ""
    end = j + 1
    while j >= 0 and (code_out[j].isalnum() or code_out[j] in ("_", "$")):
        j -= 1
    k = j
    while k >= 0 and code_out[k].isspace():
        k -= 1
    if k >= 0 and code_out[k] == ".":
        return ""
    return "".join(code_out[j + 1:end])


def _js_slash_starts_regex(code_out: list[str]) -> bool:
    """Return True when a '/' at the current position can start a JS regex literal."""
    j = len(code_out) - 1
    while j >= 0 and code_out[j].isspace():
        j -= 1
    if j < 0:
        return True
    ch = code_out[j]
    if ch in ("+", "-") and j > 0 and code_out[j - 1] == ch:
        return False
    if ch in _JS_REGEX_PREV_CHARS:
        return True
    if ch == ")":
        depth = 0
        while j >= 0:
            if code_out[j] == ")":
                depth += 1
            elif code_out[j] == "(":
                depth -= 1
                if depth == 0:
                    return _prev_ident(code_out, j - 1) in _JS_REGEX_CONDITION_KEYWORDS
            j -= 1
        return False
    if ch == "}":
        depth = 0
        while j >= 0:
            if code_out[j] == "}":
                depth += 1
            elif code_out[j] == "{":
                depth -= 1
                if depth == 0:
                    k = j - 1
                    while k >= 0 and code_out[k].isspace():
                        k -= 1
                    if k < 0:
                        return True
                    prev_ch = code_out[k]
                    if prev_ch in ("=", "(", ",", "[", "?", ":") or (
                        prev_ch == ">" and k > 0 and code_out[k - 1] == "="
                    ):
                        return False
                    if _prev_ident(code_out, k) in ("return", "throw", "yield", "await"):
                        return False
                    return True
            j -= 1
        return True
    if ch.isalnum() or ch in ("_", "$"):
        word = _prev_ident(code_out, j)
        if word in _JS_REGEX_PREV_KEYWORDS:
            return True
        if word == "of":
            depth = 0
            k = j
            while k >= 0:
                if code_out[k] == ")":
                    depth += 1
                elif code_out[k] == "(":
                    if depth == 0:
                        prev_kw = _prev_ident(code_out, k - 1)
                        if prev_kw == "for":
                            return True
                        if prev_kw == "await":
                            # for await (const x of /.../)
                            p = k - 1
                            while p >= 0 and code_out[p].isspace():
                                p -= 1
                            while p >= 0 and (code_out[p].isalnum() or code_out[p] in ("_", "$")):
                                p -= 1
                            return _prev_ident(code_out, p) == "for"
                        return False
                    depth -= 1
                k -= 1
            return False
    return False


def _scan_js_range(
    src: str,
    start: int,
    code_out: list[str],
    literals: list[str],
    stop_brace: bool = False,
) -> int:
    """Scan JS code from start, appending code/placeholders to code_out and strings to literals."""
    i = start
    n = len(src)
    brace_depth = 0
    while i < n:
        ch = src[i]
        if stop_brace:
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                if brace_depth == 0:
                    return i + 1
                brace_depth -= 1
        if ch in ("'", '"'):
            quote = ch
            i += 1
            chars: list[str] = []
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    chars.append(c)
                    chars.append(src[i + 1])
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                chars.append(c)
                i += 1
            idx = len(literals)
            literals.append("".join(chars))
            code_out.append(f"{quote}__JS_STR_{idx}__{quote}")
            continue
        if ch == "`":
            i += 1
            chars = []
            inline_exprs: list[str] = []
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    chars.append(c)
                    chars.append(src[i + 1])
                    i += 2
                    continue
                if c == "$" and i + 1 < n and src[i + 1] == "{":
                    expr_start = i + 2
                    expr_buf: list[str] = []
                    i = _scan_js_range(
                        src, expr_start, expr_buf, literals, stop_brace=True
                    )
                    chars.append("${_}")
                    inline_exprs.append("".join(expr_buf))
                    continue
                if c == "`":
                    i += 1
                    break
                chars.append(c)
                i += 1
            idx = len(literals)
            literals.append("".join(chars))
            code_out.append(f"`__JS_STR_{idx}__`")
            for expr in inline_exprs:
                if expr.strip():
                    code_out.append(f" ({expr}) ")
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            code_out.append(" ")
            i += 2
            while i < n and src[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            code_out.append(" ")
            i += 2
            while i < n:
                if src[i] == "*" and i + 1 < n and src[i + 1] == "/":
                    i += 2
                    break
                if src[i] in "\r\n":
                    code_out.append(src[i])
                i += 1
            continue
        if ch == "/" and _js_slash_starts_regex(code_out):
            i += 1
            in_class = False
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                    i += 1
                    continue
                if c == "]" and in_class:
                    in_class = False
                    i += 1
                    continue
                if c == "/" and not in_class:
                    i += 1
                    while i < n and src[i].isalpha():
                        i += 1
                    break
                if c in "\r\n":
                    break
                i += 1
            code_out.append(" __JS_RE__ ")
            continue
        code_out.append(ch)
        i += 1
    return i


def scan_js_code_and_strings(src: str) -> tuple[str, list[str]]:
    """Strip JS comments and regex literals, replacing strings with indexed placeholders."""
    code_out: list[str] = []
    literals: list[str] = []
    _scan_js_range(src, 0, code_out, literals, stop_brace=False)
    return "".join(code_out), literals


def decode_js_str(token: str, literals: list[str]) -> str:
    m = _JS_STR_TOKEN_RE.match(token)
    return literals[int(m.group(1))] if m else token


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


def _in_scope(code: str, decl_pos: int, use_pos: int) -> bool:
    if decl_pos >= use_pos:
        return False
    depth = 0
    for ch in code[decl_pos:use_pos]:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return True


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


def collect_js_exec_str_indices(code: str, literals: list[str]) -> set[int]:
    """Return literal indices passed as command strings to JS exec/spawn calls."""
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
        for m in re.finditer(exec_fn_re + r'\s*\(\s*[\'"`]__JS_STR_(\d+)__[\'"`]', code)
        if _valid_exec(m)
    }

    str_decls = [
        (m.start(), m.group(1), int(m.group(2)))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*[\'"`]__JS_STR_(\d+)__[\'"`]',
            code,
        )
    ]
    arr_decls = [
        (m.start(), m.group(1), m.group(2))
        for m in re.finditer(
            r'(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$]))(\w+)\s*=(?!=)\s*\[([^\]]*)\]',
            code,
        )
    ]
    for_var_decls = [
        (m.start(), m.group(1), m.group(2))
        for m in re.finditer(r'\bfor\s*\(\s*(?:const|let|var)\s+(\w+)\s+of\s+(\w+)\s*\)', code)
    ]
    for_arr_decls = [
        (m.start(), m.group(1), m.group(2))
        for m in re.finditer(r'\bfor\s*\(\s*(?:const|let|var)\s+(\w+)\s+of\s+\[([^\]]*)\]\s*\)', code)
    ]

    def _resolve_var(var_name: str, use_pos: int, elem_idx: int | None = None) -> None:
        best_pos = -1
        best_kind = ""
        best_val: object = None
        if elem_idx is None:
            for pos, name, sidx in str_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "str", sidx
            for pos, name, body in for_arr_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "arr", body
            for pos, name, iter_var in for_var_decls:
                if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                    best_pos, best_kind, best_val = pos, "iter", iter_var
        for pos, name, body in arr_decls:
            if name == var_name and pos > best_pos and _in_scope(code, pos, use_pos):
                best_pos, best_kind, best_val = pos, "arr", body
        if best_kind == "str":
            exec_str_indices.add(int(best_val))
        elif best_kind == "iter":
            _resolve_var(str(best_val), best_pos, None)
        elif best_kind == "arr":
            body_str = str(best_val)
            if elem_idx is None:
                for str_idx in re.findall(r'[\'"`]__JS_STR_(\d+)__[\'"`]', body_str):
                    exec_str_indices.add(int(str_idx))
            else:
                elems = [e.strip() for e in body_str.split(",")]
                if 0 <= elem_idx < len(elems):
                    for str_idx in re.findall(r'[\'"`]__JS_STR_(\d+)__[\'"`]', elems[elem_idx]):
                        exec_str_indices.add(int(str_idx))

    def _scan_shell_args(args_body: str, call_pos: int) -> None:
        arg_elems = [e.strip() for e in args_body.split(",")]
        for idx_a in range(len(arg_elems) - 1):
            m_flag = re.fullmatch(r'[\'"`]__JS_STR_(\d+)__[\'"`]', arg_elems[idx_a])
            if not (m_flag and _is_shell_cmd_flag(literals[int(m_flag.group(1))])):
                continue
            nxt = arg_elems[idx_a + 1]
            m_str = re.match(r'[\'"`]__JS_STR_(\d+)__[\'"`]', nxt)
            if m_str:
                exec_str_indices.add(int(m_str.group(1)))
            elif re.fullmatch(r'\w+', nxt):
                _resolve_var(nxt, call_pos, None)

    spawn_alts = [r'\b(?:execFileSync|execFile|spawnSync|spawn)\b']
    spawn_aliases = sorted(
        a for a, orig in cp_aliases.items() if orig in ("execFileSync", "execFile", "spawnSync", "spawn")
    )
    if spawn_aliases:
        spawn_alts.append(r'\b(?:' + "|".join(re.escape(a) for a in spawn_aliases) + r')\b')
    spawn_fn_re = "(?:" + "|".join(spawn_alts) + ")"

    for m in re.finditer(
        spawn_fn_re + r'\s*\(\s*(?:[\'"`]__JS_STR_(\d+)__[\'"`]|(\w+))\s*,\s*(?:\[([^\]]*)\]|(\w+))',
        code,
    ):
        if spawn_aliases and m.group(0).split("(", 1)[0].strip() in spawn_aliases:
            if code[:m.start()].rstrip().endswith("."):
                continue
        exe_str_idx, exe_var, inline_args, args_var = m.group(1), m.group(2), m.group(3), m.group(4)
        exe_val = ""
        if exe_str_idx is not None:
            exe_val = literals[int(exe_str_idx)]
        elif exe_var is not None:
            best_p = -1
            for pos, name, sidx in str_decls:
                if name == exe_var and pos > best_p and _in_scope(code, pos, m.start()):
                    best_p, exe_val = pos, literals[sidx]
        if not _is_shell_exe(exe_val):
            continue
        if inline_args is not None:
            _scan_shell_args(inline_args, m.start())
        elif args_var is not None:
            best_p = -1
            best_body = ""
            for pos, name, body in arr_decls:
                if name == args_var and pos > best_p and _in_scope(code, pos, m.start()):
                    best_p, best_body = pos, body
            if best_p >= 0:
                _scan_shell_args(best_body, best_p)
    for m in re.finditer(exec_fn_re + r'\s*\(\s*(\w+)\s*[,)]', code):
        if _valid_exec(m):
            _resolve_var(m.group(1), m.start(), None)
    for m in re.finditer(exec_fn_re + r'\s*\(\s*(\w+)\s*\[\s*(\d+)\s*\]\s*[,)]', code):
        if _valid_exec(m):
            _resolve_var(m.group(1), m.start(), int(m.group(2)))
    return exec_str_indices
_JS_CMD_HEAD_RE = re.compile(
    r"^(?:python|python3|py|node|pwsh|powershell|cmd|bash|sh|git)(?:\.exe)?$",
    re.IGNORECASE,
)
_JS_SCRIPT_EXT_RE = re.compile(r"\.(?:py|mjs|js|ps1|bat|cmd|sh)$", re.IGNORECASE)


_JS_GIT_SUBCOMMANDS = {
    "diff", "show", "log", "status", "checkout", "add", "ls-files",
    "rev-parse", "apply", "grep", "cat-file", "hash-object", "check-ignore", "ls-tree",
}


def _has_prose_tokens(tokens: list[str]) -> bool:
    prev_flag = False
    for t in tokens:
        if t.startswith("-"):
            prev_flag = "=" not in t
            continue
        if prev_flag:
            prev_flag = False
            continue
        if t == "${_}":
            prev_flag = False
            continue
        if "/" not in t and "\\" not in t and not _JS_SCRIPT_EXT_RE.search(t):
            return True
    return False


def js_command_deps(
    stripped: str,
    rel: str,
    all_set: set[str],
    normalize_rel,
    path_token_re: re.Pattern[str],
    in_exec_call: bool = False,
) -> set[str]:
    """Extract repo-path dependencies from an actual JS command literal (not prose)."""
    cmd_text = stripped.replace('\\"', '"').replace("\\'", "'")
    parts = [
        m.group(1) or m.group(2) or m.group(3)
        for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'|([^\s"\';|&()<>]+)', cmd_text)
    ]
    parts = [t for t in parts if t]
    if not parts:
        return set()
    head = parts[0]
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
                    )
                )
    for raw in parts:
        if raw.startswith("-") and "=" in raw:
            raw = raw.split("=", 1)[1]
        raw = re.sub(r"^(?:\$\{_\}[/\\])+", "", raw)
        arg = normalize_rel(raw)
        if path_token_re.fullmatch(arg) and arg in all_set and arg != rel:
            found.add(arg)
    return found
