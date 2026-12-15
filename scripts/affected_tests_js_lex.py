"""Minimal JS lexical scanner for dependency extraction (comments, regexes, strings)."""
import re

_JS_REGEX_PREV_KEYWORDS = {
    "return", "case", "throw", "in", "of", "typeof", "void",
    "delete", "new", "else", "do", "yield", "await",
}
_JS_REGEX_PREV_CHARS = set("=(,[{:;!?&|^~+-*%<>")
_JS_STR_TOKEN_RE = re.compile(r"^__JS_STR_(\d+)__$")


def _js_slash_starts_regex(code_out: list[str]) -> bool:
    """Return True when a '/' at the current position can start a JS regex literal."""
    j = len(code_out) - 1
    while j >= 0 and code_out[j].isspace():
        j -= 1
    if j < 0:
        return True
    ch = code_out[j]
    if ch in _JS_REGEX_PREV_CHARS:
        return True
    if ch.isalnum() or ch in ("_", "$"):
        end = j + 1
        while j >= 0 and (code_out[j].isalnum() or code_out[j] in ("_", "$")):
            j -= 1
        word = "".join(code_out[j + 1:end])
        return word in _JS_REGEX_PREV_KEYWORDS
    return False


def scan_js_code_and_strings(src: str) -> tuple[str, list[str]]:
    """Strip JS comments and regex literals, replacing strings with indexed placeholders."""
    code_out: list[str] = []
    literals: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in ("'", '"', "`"):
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
            code_out.append(" / / ")
            continue
        code_out.append(ch)
        i += 1
    return "".join(code_out), literals


def decode_js_str(token: str, literals: list[str]) -> str:
    m = _JS_STR_TOKEN_RE.match(token)
    return literals[int(m.group(1))] if m else token
