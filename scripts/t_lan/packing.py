"""Short-job packing detector, actionable split guidance, domain boundaries, and transport gate."""

from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import Path
from typing import Any

from routing_guard import is_disabled

from ._foundation import bridge, bridge_syntax, shell_cmd
from .models import EXIT_INVALID, TLanError, build_next_actions

# Permit only known non-mutating commands. New Git commands and aliases are
# routed through the Git workflow until their read-only forms are supported.
_GIT_READ_ONLY_SUBCOMMANDS = frozenset(
    {"status", "rev-parse", "rev-list", "ls-files", "ls-tree", "show-ref", "diff", "log", "show"}
)
_GIT_OPTS_WITH_VALUE = frozenset({"--git-dir", "--work-tree", "--namespace"})
_GIT_GLOBAL_READ_ONLY_FLAGS = frozenset({"--no-pager", "--no-optional-locks", "--bare"})
_GIT_BRANCH_READ_ONLY_FLAGS = frozenset(
    {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--show-current", "--no-abbrev", "--no-color", "--no-column"}
)
_GIT_BRANCH_QUERY_VALUE_FLAGS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at"})
_GIT_BRANCH_VALUE_FLAGS = _GIT_BRANCH_QUERY_VALUE_FLAGS | frozenset({"--sort", "--format", "--abbrev", "--color", "--column"})
_GIT_MUTATION_RE = re.compile(
    r"(?i)(?:^|[\s'\"\\/;&|])git(?:\.exe)?\s+(?:push|commit|rebase|merge|cherry-pick|tag|am|reset|add|rm|mv|restore|checkout|switch|pull|fetch|clean|stash|revert|apply|clone|init|worktree)\b"
)
_GITLAB_RE = re.compile(r"(?i)(?:^|[\s'\"\\/])(?:dp\s+)?glab(?:\.exe)?\b|/-/merge_requests/\d+")
_JIRA_BOUNDARY_RE = re.compile(
    r"(?i)(?:^|[\s'\"\\/])(?:t-jira(?:\.mjs)?|jira(?:-cli)?|acli)(?:\s|$)|/rest/api/(?:2|3|latest)/"
)
_POWERSHELL_BINS = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_CMD_BINS = frozenset({"cmd", "cmd.exe"})
_POSIX_SHELL_BINS = frozenset({"sh", "sh.exe", "bash", "bash.exe", "zsh"})


def _is_git_branch_mutating(tail_tokens: list[str]) -> bool:
    has_list = False
    has_query_filter = False
    positional: list[str] = []
    idx = 0
    while idx < len(tail_tokens):
        opt = tail_tokens[idx].strip("'\"")
        opt_lower = opt.lower()
        if opt_lower == "--":
            positional.extend(t.strip("'\"") for t in tail_tokens[idx + 1 :])
            break
        if opt_lower == "--list":
            has_list = True
            idx += 1
            continue
        if "=" in opt_lower:
            flag_name = opt_lower.split("=", 1)[0]
            if flag_name in _GIT_BRANCH_QUERY_VALUE_FLAGS:
                has_query_filter = True
                idx += 1
                continue
            if flag_name in _GIT_BRANCH_VALUE_FLAGS:
                idx += 1
                continue
            return True
        if opt_lower in _GIT_BRANCH_VALUE_FLAGS:
            if opt_lower in _GIT_BRANCH_QUERY_VALUE_FLAGS:
                has_query_filter = True
                idx += 2
            elif opt_lower in {"--abbrev", "--color", "--column"}:
                idx += 1
            else:
                idx += 2
            continue
        if opt_lower in _GIT_BRANCH_READ_ONLY_FLAGS:
            idx += 1
            continue
        if opt.startswith("-"):
            return True
        positional.append(opt)
        idx += 1
    return bool(positional) and not (has_list or has_query_filter)


def _has_git_mutation(raw_command: str) -> bool:
    if _GIT_MUTATION_RE.search(raw_command):
        return True
    try:
        tokens = shlex.split(raw_command, posix=False)
    except ValueError:
        tokens = raw_command.split()
    n = len(tokens)
    for i, raw_tok in enumerate(tokens):
        tok_clean = raw_tok.strip("'\"&")
        name = Path(tok_clean).name.lower() if tok_clean else ""
        if name not in ("git", "git.exe"):
            continue
        j = i + 1
        while j < n:
            opt = tokens[j].strip("'\"")
            opt_lower = opt.lower()
            if opt == "-C" or opt_lower in _GIT_OPTS_WITH_VALUE:
                j += 2
                continue
            if opt_lower in _GIT_GLOBAL_READ_ONLY_FLAGS or opt_lower.split("=", 1)[0] in _GIT_OPTS_WITH_VALUE:
                j += 1
                continue
            if opt_lower == "config":
                tail = [t.strip("\'\"").lower() for t in tokens[j + 1:]]
                read_flags = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l", "--show-origin", "--show-scope", "--name-only", "--includes", "--no-includes", "--local", "--global", "--system", "--worktree", "--null", "-z"}
                if any(t in ("--add", "--replace-all", "--unset", "--unset-all", "--rename-section", "--remove-section", "--edit", "-e") for t in tail):
                    return True
                if any(t in ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l") for t in tail):
                    return False
                return any(t.startswith("-") and t not in read_flags for t in tail) or len([t for t in tail if not t.startswith("-")]) > 1
            if opt_lower == "branch":
                return _is_git_branch_mutating(tokens[j + 1 :])
            if opt_lower == "remote":
                tail = [t.strip("'\"").lower() for t in tokens[j + 1:]]
                subcommands = [token for token in tail if token not in {"-v", "--verbose"}]
                return bool(subcommands and subcommands[0] not in {"get-url", "show"})
            if opt_lower in _GIT_READ_ONLY_SUBCOMMANDS:
                return any(
                    token.strip("'\"").split("=", 1)[0].lower()
                    in {"--output", "--ext-diff", "--textconv", "--no-index"}
                    for token in tokens[j + 1:]
                )
            return opt_lower not in {"--version", "version", "--help"}
        return True
    return False


def _inspect_shell_argv(argv_list: list[str], dialect: str, target: str) -> None:
    exe = Path(argv_list[0]).name.lower()
    args = argv_list[1:]
    if exe in _POWERSHELL_BINS:
        ps_body: str | None = None
        encoded: str | None = None
        idx = 0
        while idx < len(args):
            flag = args[idx].lower()
            if flag in ("-command", "-c") and idx + 1 < len(args):
                ps_body = " ".join(args[idx + 1 :])
                break
            if flag in ("-encodedcommand", "-ec", "-e") and idx + 1 < len(args):
                encoded = args[idx + 1]
                break
            if flag in ("-executionpolicy", "-ep", "-windowstyle", "-w", "-outputformat", "-of", "-inputformat", "-if", "-version", "-v") and idx + 1 < len(args):
                idx += 2
                continue
            if flag.startswith("-"):
                idx += 1
                continue
            ps_body = " ".join(args[idx:])
            break
        if encoded is not None:
            try:
                ps_body = base64.b64decode(encoded, validate=True).decode("utf-16-le")
            except Exception as exc:
                raise TLanError(
                    "command_unsafe",
                    f"Refused opaque PowerShell -EncodedCommand in --argv-json: {exc}",
                    exit_code=EXIT_INVALID,
                ) from exc
            check_domain_boundaries(ps_body, allow_routing_exceptions=False)
        if ps_body:
            check_domain_boundaries(ps_body, allow_routing_exceptions=False)
            segs, ops = _detect_compound_segments(ps_body, "powershell")
            if ops and (len(segs) > 1 or "newline-script" in ops):
                _raise_split_guidance(segs, dialect, target, ops)
    elif exe in _CMD_BINS:
        for idx, tok in enumerate(args):
            if tok.lower() in ("/c", "/k") and idx + 1 < len(args):
                cmd_body = " ".join(args[idx + 1 :])
                check_domain_boundaries(cmd_body, allow_routing_exceptions=False)
                segs, ops = _detect_compound_segments(cmd_body, "cmd")
                if ops and (len(segs) > 1 or "newline-script" in ops):
                    _raise_split_guidance(segs, dialect, target, ops)
                break
    elif exe in _POSIX_SHELL_BINS:
        for idx, tok in enumerate(args):
            if tok == "-c" and idx + 1 < len(args):
                sh_body = args[idx + 1]
                check_domain_boundaries(sh_body, allow_routing_exceptions=False)
                segs, ops = _detect_compound_segments(sh_body, "cmd")
                if ops and (len(segs) > 1 or "newline-script" in ops):
                    _raise_split_guidance(segs, dialect, target, ops)
                break


def _split_unquoted(text: str, operators: tuple[str, ...]) -> list[str]:
    """Split text on unquoted multi/single-char operators cleanly."""
    parts: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    ops_sorted = sorted(operators, key=len, reverse=True)
    while i < n:
        ch = text[i]
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            matched_op = next((op for op in ops_sorted if text.startswith(op, i)), None)
            if matched_op is not None:
                seg = "".join(cur).strip()
                if seg:
                    parts.append(seg)
                cur = []
                i += len(matched_op)
                continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _detect_compound_segments(command_text: str, dialect: str) -> tuple[list[str], list[str]]:
    """Detect newlines, compound chaining, or packed multi-step scripts outside quotes."""
    stripped = command_text.strip()
    if not stripped:
        return [], []
    if "\n" in stripped or "\r" in stripped:
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        return (lines if len(lines) > 1 else [stripped]), ["newline-script"]

    analysis_target = stripped
    # If already wrapped with canonical powershell launcher, inspect its inner -Command script.
    if dialect == "powershell":
        inner, _, refusal = bridge_syntax._extract_ps_script(stripped)
        if refusal is None and inner is not None:
            analysis_target = inner.strip()
            # Leading PowerShell `&` call operator is allowed for ONE call.
            if analysis_target.startswith("&"):
                analysis_target = analysis_target[1:].lstrip()

    found_ops: list[str] = []
    in_single = False
    in_double = False
    i = 0
    while i < len(analysis_target):
        ch = analysis_target[i]
        if ch == "'" and not in_double and dialect == "powershell":
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if analysis_target.startswith("&&", i):
                found_ops.append("&&")
                i += 2
                continue
            if analysis_target.startswith("||", i):
                found_ops.append("||")
                i += 2
                continue
            if ch in (";", "&", "|"):
                found_ops.append(ch)
        i += 1

    if not found_ops:
        return [stripped], []

    segments = _split_unquoted(analysis_target, ("&&", "||", ";", "&", "|"))
    if dialect == "powershell" and any(op in (";", "&&", "||", "&") for op in found_ops):
        return segments, sorted(set(found_ops))
    if dialect == "powershell" and len(segments) > 1 and "|" in found_ops:
        return segments, ["|"]
    if dialect == "cmd" and found_ops:
        return segments, sorted(set(found_ops))
    return [stripped], []


def check_domain_boundaries(raw_command: str, *, allow_routing_exceptions: bool = True) -> None:
    """Enforce clean tool ownership: Git/GitLab -> t-git/t-gitlab, Jira -> t-jira."""
    if _GITLAB_RE.search(raw_command) and not (allow_routing_exceptions and is_disabled("gitlab", raw_command)):
        hint = (
            "Use `scripts/t-gitlab.py` for GitLab MR/CI operations over the signed bridge, "
            "or with direct user confirmation run `t-lan routing disable --service gitlab --command <exact> --user-authorized`"
            if allow_routing_exceptions
            else "Use `scripts/t-gitlab.py` for GitLab MR/CI operations over the signed bridge (--argv-json does not support routing exceptions)"
        )
        raise TLanError(
            "boundary_gitlab_delegation",
            "GitLab MR and CI actions stay with `t-gitlab`, not generic `t-lan` queue jobs",
            exit_code=EXIT_INVALID,
            hint=hint,
            next_actions=build_next_actions(
                [{"kind": "t-gitlab", "command": "t-gitlab --help", "reason": "Use dedicated GitLab CLI", "args": {}}]
            ),
        )
    if _has_git_mutation(raw_command):
        raise TLanError(
            "boundary_git_delegation",
            "Git mutations (add/commit/push/rebase/merge/checkout/tag) stay with `t-git`/`t-gitlab`, not `t-lan` short jobs",
            exit_code=EXIT_INVALID,
            hint="Use `t-gitlab` / `docs/dell-lan.md` for Git and branch publication; keep publication contents caller-owned",
            next_actions=build_next_actions(
                [{"kind": "t-gitlab", "command": "t-gitlab workflows", "reason": "See canonical Git/GitLab workflows", "args": {}}]
            ),
        )
    if _JIRA_BOUNDARY_RE.search(raw_command) and not (allow_routing_exceptions and is_disabled("jira", raw_command)):
        hint = (
            "Use `scripts/t-jira.mjs` (`docs/t-jira.md`) on Lenovo for Jira reads, writes, and recovery, "
            "or with direct user confirmation run `t-lan routing disable --service jira --command <exact> --user-authorized`"
            if allow_routing_exceptions
            else "Use `scripts/t-jira.mjs` (`docs/t-jira.md`) on Lenovo for Jira reads, writes, and recovery (--argv-json does not support routing exceptions)"
        )
        raise TLanError(
            "boundary_jira_delegation",
            "Jira operations stay with `t-jira`, not ad-hoc `t-lan` queue commands",
            exit_code=EXIT_INVALID,
            hint=hint,
            next_actions=build_next_actions(
                [{"kind": "t-jira", "command": "t-jira --help --json", "reason": "Use dedicated Jira CLI", "args": {}}]
            ),
        )


def prepare_short_command(
    *,
    command: str | None,
    argv_json: str | None,
    dialect: str,
    timeout_seconds: int,
    target: str,
) -> dict[str, Any]:
    """Validate short-job boundaries, packing rules, and transport syntax on Dell."""
    if dialect not in bridge_syntax.SUPPORTED_DIALECTS:
        raise TLanError(
            "invalid_dialect",
            f"--dialect must be 'powershell' or 'cmd' (got {dialect!r})",
            exit_code=EXIT_INVALID,
        )
    if timeout_seconds < 1 or timeout_seconds > bridge.MAX_EXECUTION_TIMEOUT_SECONDS:
        raise TLanError(
            "packed_operation_refused",
            f"Timeout {timeout_seconds}s exceeds short-job limit ({bridge.MAX_EXECUTION_TIMEOUT_SECONDS}s); split long work into bounded steps",
            exit_code=EXIT_INVALID,
            hint="Break long tasks into steps <= 600s and orchestrate via `t-lan pipeline`",
        )

    argv_list: list[str] | None = None
    if argv_json is not None:
        try:
            parsed = json.loads(argv_json)
        except json.JSONDecodeError as exc:
            raise TLanError("invalid_argv", f"--argv-json is not valid JSON: {exc}", exit_code=EXIT_INVALID) from exc
        if not isinstance(parsed, list) or not parsed or not all(isinstance(x, str) and x for x in parsed):
            raise TLanError("invalid_argv", "--argv-json must be a non-empty list of strings", exit_code=EXIT_INVALID)
        argv_list = parsed
        raw_check_text = " ".join(argv_list)
    elif command is not None and command.strip():
        raw_check_text = command.strip()
    else:
        raise TLanError("missing_command", "Pass --command, --command-file, or --argv-json", exit_code=EXIT_INVALID)

    check_domain_boundaries(raw_check_text, allow_routing_exceptions=argv_list is None)

    if argv_list is not None:
        for item in argv_list:
            if "\n" in item or "\r" in item:
                segs = [ln.strip() for ln in item.splitlines() if ln.strip()]
                if len(segs) > 1:
                    _raise_split_guidance(segs, dialect, target, ["multiline-arg"])
        _inspect_shell_argv(argv_list, dialect, target)
        try:
            transport_cmd = shell_cmd.build_for_transport(argv_list, dialect)
        except shell_cmd.ShellDialectError as exc:
            raise TLanError("command_unsafe", f"Argv cannot be rendered for {dialect}: {exc}", exit_code=EXIT_INVALID) from exc
    else:
        segments, ops = _detect_compound_segments(raw_check_text, dialect)
        if ops and len(segments) > 1:
            _raise_split_guidance(segments, dialect, target, ops)
        if ops and "newline-script" in ops:
            _raise_split_guidance(segments, dialect, target, ops)
        if dialect == "powershell" and bridge_syntax._split_launcher(raw_check_text) is None:
            if '"' in raw_check_text:
                raise TLanError(
                    "command_unsafe",
                    "Bare PowerShell command with double quotes cannot be safely launcher-wrapped; pass --argv-json instead",
                    exit_code=EXIT_INVALID,
                )
            transport_cmd = f'{shell_cmd.POWERSHELL_LAUNCHER} "{raw_check_text}"'
        else:
            transport_cmd = raw_check_text

    problem = bridge_syntax.check(transport_cmd, dialect)
    if problem:
        raise TLanError(
            "syntax_refused",
            problem,
            exit_code=EXIT_INVALID,
            hint="Fix shell quoting/syntax or pass --argv-json for safe deterministic transport rendering",
        )
    return {
        "dialect": dialect,
        "transport_command": transport_cmd,
        "argv": argv_list,
    }


def _raise_split_guidance(segments: list[str], dialect: str, target: str, ops: list[str]) -> None:
    proposed = [
        {"id": f"step-{idx}", "command": seg, "dialect": dialect}
        for idx, seg in enumerate(segments, start=1)
    ]
    first = proposed[0]["command"]
    raise TLanError(
        "packed_operation_refused",
        f"Refused packed multi-action command ({', '.join(ops)}; {len(proposed)} segments). Split into verified short steps.",
        exit_code=EXIT_INVALID,
        hint="Run one short step per `t-lan run` call or submit ordered steps via `t-lan pipeline --steps-file <path>` so each step verifies and halts progression on failure/unknown.",
        details={"detected_operators": ops, "segment_count": len(proposed), "proposed_steps": proposed},
        next_actions=build_next_actions(
            [
                {
                    "kind": "pipeline",
                    "command": f"t-lan pipeline --target {target} --steps-file <steps.json>",
                    "reason": "Execute split steps with per-step MAC verification and dependency stop-on-error",
                    "args": {"target": target, "steps": proposed},
                },
                {
                    "kind": "run",
                    "command": f"t-lan run --target {target} --dialect {dialect} --command {json.dumps(first)}",
                    "reason": "Execute only the first split step and verify before running the next",
                    "args": {"target": target, "dialect": dialect, "command": first},
                },
            ]
        ),
    )
