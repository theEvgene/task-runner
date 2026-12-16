"""Minimal JS lexical scanner for dependency extraction (comments, regexes, strings)."""
import re

_JS_REGEX_PREV_KEYWORDS = {
    "return", "case", "throw", "in", "instanceof", "typeof", "void",
    "delete", "new", "else", "do", "yield", "await", "default",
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
            while i < n and src[i] not in "\r\n\u2028\u2029":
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
                if c in "\r\n\u2028\u2029":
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


def _bracket_body(code: str, open_pos: int, open_ch: str = "[", close_ch: str = "]") -> str:
    """Return the slice inside balanced brackets starting at open_pos."""
    depth = 0
    for i in range(open_pos, len(code)):
        ch = code[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return code[open_pos + 1 : i]
    return ""


def _first_call_arg(code: str, open_paren_pos: int) -> str:
    """Return the first argument slice inside (...) starting at open_paren_pos."""
    body = _bracket_body(code, open_paren_pos, "(", ")")
    return _split_top_level_commas(body)[0]


def _preceded_by_branch(code: str, pos: int) -> bool:
    """Recognize writes guarded by if/else or a short-circuit operator."""
    i = pos - 1
    while i >= 0 and (code[i].isspace() or code[i] == "("):
        i -= 1
    if i < 0:
        return False
    if i >= 1 and code[i - 1 : i + 1] in ("&&", "||", "??"):
        return True
    if i >= 3 and code[i - 3 : i + 1] == "else" and (i == 3 or not (code[i - 4].isalnum() or code[i - 4] in ("_", "$"))):
        return True
    if code[i] != ")":
        return False
    depth = 0
    while i >= 0:
        if code[i] == ")":
            depth += 1
        elif code[i] == "(":
            depth -= 1
            if depth == 0:
                j = i - 1
                while j >= 0 and code[j].isspace():
                    j -= 1
                return (
                    j >= 1
                    and code[j - 1 : j + 1] == "if"
                    and (j == 1 or not (code[j - 2].isalnum() or code[j - 2] in ("_", "$")))
                )
        i -= 1
    return False


def _function_scope(code: str, pos: int) -> int:
    """Identify the innermost enclosing function or the script scope."""
    starts = re.finditer(r'(?:\bfunction\b[^{]*|=>\s*)\{', code[:pos])
    for match in reversed(list(starts)):
        if match.end() == pos or _in_scope(code, match.end(), pos):
            return match.end()
    return 0


def _ungroup(expr: str) -> str:
    expr = expr.strip()
    while expr.startswith("(") and expr.endswith(")"):
        body = _bracket_body(expr, 0, "(", ")")
        if len(body) != len(expr) - 2:
            break
        expr = body.strip()
    return expr


def _literal_operand(expr: str, pending: list[str] | None = None) -> int | None:
    """Keep each interpolation separate for callers handling diagnostic output."""
    methods = "trim|trimStart|trimEnd|toString"
    if pending is not None:
        methods += "|toLowerCase|toUpperCase"
    expr = _ungroup(re.sub(rf'(?:\s*\.\s*(?:{methods})\s*\(\s*\))+$', '', expr))
    match = re.match(r"""['"`]__JS_STR_(\d+)__['"`]""", expr)
    if not match:
        return None
    rest = expr[match.end():].lstrip()
    groups = []
    while expr.startswith("`") and rest.startswith("("):
        body = _bracket_body(rest, 0, "(", ")")
        if not body:
            return None
        groups.append(body)
        rest = rest[len(body) + 2:].lstrip()
    if rest:
        return None
    if pending is not None:
        pending.extend(groups)
    return int(match.group(1))


def _static_concat_index(expr: str, literals: list[str]) -> int | None:
    """Keep complete command arguments before the first dynamic operand."""
    parts = _split_top_level_sep(_ungroup(expr), "+")
    if len(parts) < 2:
        return None
    values = []
    for part in parts:
        index = _literal_operand(_ungroup(part))
        if index is None:
            if not values:
                return None
            # Use the template placeholder so a partial last path stays partial.
            values.append("${_}")
            break
        values.append(literals[index])
    literals.append("".join(values))
    return len(literals) - 1


_IDENT = r"(?!\d)[\w$]+"
_NEXT_IDENT = re.compile(rf"\s*({_IDENT})")


def _scalar_assignments(code: str, literals: list[str]):
    pattern = rf'(?:(\b(?:const|let|var)\s+)|(?<![.\w$]))({_IDENT})\s*=(?![=>])'
    for match in re.finditer(pattern, code):
        expr = _ungroup(_expression_at(code, match.end()))
        value = _conditional_branches(expr)
        if value is None:
            value = _literal_operand(expr)
        if value is None:
            value = _static_concat_index(expr, literals)
        if value is not None:
            yield match.start(), match.group(2), value, bool(match.group(1))


def _writes_outer_binding(code: str, name: str, pos: int, use: int) -> bool:
    """A closed block can update a visible binding, but not through a local declaration."""
    if re.match(r"var\s", code[pos:]):
        return _function_scope(code, pos) == _function_scope(code, use)
    if re.match(r"(?:let|const)\s", code[pos:]):
        return False
    declarations = re.finditer(rf"\b(?:let|const|var)\s+{re.escape(name)}(?![\w$])", code[:pos])
    for decl in reversed(list(declarations)):
        start = decl.start()
        if _in_scope(code, start, pos):
            return _in_scope(code, start, use) and _function_scope(code, start) == _function_scope(code, pos)
    return False


def _conditional_branches(expr: str) -> tuple[str, str] | None:
    """Split a ternary first, then a top-level short-circuit expression."""
    expr = _ungroup(expr)
    depth = pending = start = 0
    fallback = None
    for i, ch in enumerate(expr):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0:
            if fallback is None and expr.startswith(("||", "??", "&&"), i):
                fallback = i
            if ch == "?" and not expr.startswith(("?.", "??"), i) and expr[i-1:i] != "?":
                if not pending:
                    start = i + 1
                pending += 1
            elif ch == ":" and pending:
                pending -= 1
                if not pending:
                    return expr[start:i].strip(), expr[i+1:].strip()
    if fallback is not None:
        return expr[:fallback].strip(), expr[fallback+2:].strip()
    return None


def _expression_at(code: str, start: int) -> str:
    """Read a masked expression up to its enclosing delimiter."""
    depth = 0
    for i in range(start, len(code)):
        ch = code[i]
        if not depth and ch in ",;)]}":
            return code[start:i].strip()
        if not depth and ch in "\r\n\u2028\u2029":
            # A new identifier after a complete operand starts another statement.
            left = code[start:i].rstrip()
            if left and (left[-1].isalnum() or left[-1] in "_$)]}'\"`"):
                following = _NEXT_IDENT.match(code, i)
                if following and following.group(1) not in ("in", "instanceof"):
                    return left.lstrip()
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
    return code[start:].strip()


def collect_js_diag_str_indices(code: str) -> set[int]:
    """Return literal indices passed directly to Error/console/throw diagnostics."""
    out: set[int] = set()
    for m in re.finditer(r'\bthrow\b|(?:(?:\bnew\s+)?\b\w*Error|\bconsole\.\w+)\s*\(', code):
        if m.group() == "throw":
            pending = [_expression_at(code, m.end())]
        else:
            pending = _split_top_level_commas(_bracket_body(code, m.end() - 1, "(", ")"))
        while pending:
            part = _ungroup(pending.pop())
            branches = _conditional_branches(part)
            if branches:
                pending.extend(branches)
                continue
            terms = _split_top_level_sep(part, "+")
            if len(terms) > 1:
                pending.extend(terms)
                continue
            index = _literal_operand(part, pending)
            if index is not None:
                out.add(index)
    return out


def _split_unquoted_subcmds(cmd_text: str, strip_hash_comments: bool = True) -> list[str]:
    """Split a shell command string on unquoted &&, ||, &, ;, |, or newline."""
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    paren_depth = 0
    i = 0
    n = len(cmd_text)
    while i < n:
        ch = cmd_text[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd_text[i + 1])
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if strip_hash_comments and paren_depth == 0 and ch == "#" and (not buf or buf[-1].isspace()):
            while i < n and cmd_text[i] != "\n":
                i += 1
            continue
        if paren_depth == 0 and ch in ("&", "|", ";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                out.append(seg)
            buf = []
            if ch in ("&", "|") and i + 1 < n and cmd_text[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        out.append(seg)
    return out


def _split_top_level_sep(body: str, sep: str) -> list[str]:
    """Split a JS expression body on top-level sep only (respecting (), [], {})."""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in body:
        if ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == sep and depth == 0:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf).strip())
    return out


def _split_top_level_commas(body: str) -> list[str]:
    """Split a JS array/argument body on top-level commas only (respecting (), [], {})."""
    return _split_top_level_sep(body, ",")


_JS_CMD_HEAD_RE = re.compile(
    r"^(?:python|python3|py|node|pwsh|powershell|cmd|bash|sh|git)(?:\.exe)?$",
    re.IGNORECASE,
)
_JS_SCRIPT_EXT_RE = re.compile(r"\.(?:py|mjs|js|ps1|bat|cmd|sh)$", re.IGNORECASE)
_JS_GIT_SUBCOMMANDS = {
    "diff", "show", "log", "status", "checkout", "add", "ls-files",
    "rev-parse", "apply", "grep", "cat-file", "hash-object", "check-ignore", "ls-tree",
}
_DIAG_PROSE_WORDS = frozenset(
    {"failed", "error", "errors", "exited", "crashed", "missing", "invalid", "unavailable"}
)


def _has_prose_tokens(tokens: list[str]) -> bool:
    prev_flag = False
    for t in tokens:
        if t.startswith("-"):
            prev_flag = "=" not in t
            continue
        if t.lower() in _DIAG_PROSE_WORDS:
            return True
        if prev_flag:
            prev_flag = False
            continue
        if t == "${_}":
            prev_flag = False
            continue
        if "/" not in t and "\\" not in t and not _JS_SCRIPT_EXT_RE.search(t):
            return True
    return False
