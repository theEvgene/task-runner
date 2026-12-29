"""Conservative timing-only selector classification for affected_tests."""

from __future__ import annotations

import re
from pathlib import Path

from affected_tests_git import changed_diff as _git_changed_diff

# Timing instrumentation is passive/additive and is proved by the dedicated
# root contract test. Pure logging insertions must not fan out to every
# transitive consumer of logging/CLI modules. Existing shared files qualify
# only when the diff is insertion-only and every added line is unmistakably
# logging instrumentation; any deletion, computation change, or mixed edit
# falls back to the normal dependency graph.
_TIMING_DEDICATED = frozenset({
    "scripts/operation_timings.py",
    "scripts/operation_timings_cli.py",
    "scripts/operation_timings_summary.py",
    "scripts/t-timings.py",
    "scripts/t_jira/timings.mjs",
    "tests/test_operation_timings.py",
    "tests/operation_timings_integration.py",
})
_TIMING_DOCS = frozenset({"docs/operation-timings.md"})
_TIMING_HOOKS = frozenset({
    "scripts/jira_protocol/protocol.mjs",
    "scripts/lan_bridge/wait.py",
    "scripts/t-jira-auth-auto.mjs",
    "scripts/t-jira-auth-core.mjs",
    "scripts/t-jira.mjs",
    "scripts/t_git/cli.py",
    "scripts/t_git/logging_jsonl.py",
    "scripts/t_gitlab/bridge_runner.py",
    "scripts/t_gitlab/devplatform.py",
    "scripts/t_gitlab/gitlab_client.py",
    "scripts/t_gitlab/logging_jsonl.py",
    "scripts/t_lan/logging_jsonl.py",
})
_TIMING_SUITE_FILE = "tests/test_operation_timings.py"

# Deliberately small common subset of JS and Python. Only literal arguments
# are safe here. Even property reads can invoke getters.
_LITERAL = r"""(?:'[^'\\\r\n]*'|"[^"\\\r\n]*"|[0-9]+|\{\s*\}|\[\s*\])"""
_ARGS = rf"\(\s*(?:{_LITERAL}(?:\s*,\s*{_LITERAL})*\s*,?\s*)?\)"
_CALL = re.compile(rf"(?:recordTimingEvent|record_event|record_from_log)[ \t]*{_ARGS}[ \t]*;?")
_IMPORT = re.compile(
    r"from operation_timings import (?:record_event|record_from_log)|"
    r"""import\s*\{\s*recordTimingEvent\s*\}\s*from\s*(['"])\.\.?/t_jira/timings\.mjs\1;?"""
)


def _pure_hunk(lines: list[str]) -> bool:
    # Validate a complete guard in one hunk. Never accept isolated control
    # flow lines that could wrap unrelated existing code.
    code = [line.strip(" \t\r") for line in lines if line.strip(" \t\r")]
    if code and code[0].startswith("# operation-timings:"):
        code.pop(0)
    if code and code[0] == "try:" and code[-2:] == ["except Exception:", "pass"]:
        code = code[1:-2]
    if code and _IMPORT.fullmatch(code[0]):
        code.pop(0)
    return bool(_CALL.fullmatch("\n".join(code)))


def _timing_patch_is_pure(patch: str, *, javascript: bool = False) -> bool:
    """With one context line, only a contiguous append can lack trailing context."""
    hunks: list[list[str]] = []
    in_hunk = False
    for raw in patch.split("\n"):
        if raw.startswith("diff --git "):
            in_hunk = False
            continue
        if raw.startswith("@@ "):
            hunks.append([])
            in_hunk = True
            continue
        if raw.startswith(("Binary files ", "GIT binary patch", "rename ", "copy ",
                           "old mode ", "new mode ", "deleted file ", "new file ")):
            return False
        # Inside a hunk, +++ and --- can be JavaScript operators.
        if not in_hunk and raw.startswith(("--- ", "+++ ")):
            continue
        if raw.startswith("-"):
            return False
        if in_hunk and raw.startswith(" "):
            # Even a literal call can take over an unbraced if's body.
            if hunks[-1] or raw.rstrip().endswith("\\"):
                return False
            if javascript and not raw.rstrip().endswith((";", "}")):
                return False
            continue
        if raw.startswith("+"):
            if not in_hunk:
                return False
            if not hunks[-1] and raw[1:].startswith((" ", "\t")):
                return False
            hunks[-1].append(raw[1:])
    return bool(hunks) and all(_pure_hunk(lines) for lines in hunks)


def _timing_only_paths(
    root: Path,
    changed: list[str],
    *,
    base: str | None = None,
    head: str | None = None,
) -> set[str]:
    qualified: set[str] = set()
    for rel in changed:
        if rel in _TIMING_DEDICATED or rel in _TIMING_DOCS:
            qualified.add(rel)
        elif rel in _TIMING_HOOKS:
            patch = _git_changed_diff(root, base=base, head=head, paths=[rel])
            if _timing_patch_is_pure(patch, javascript=rel.endswith(".mjs")):
                qualified.add(rel)
    return qualified
