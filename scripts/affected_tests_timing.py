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

_LOGGING_CALL_RE = re.compile(r"\b(?:record_event|record_from_log|recordTimingEvent)\s*\(")
_LOGGING_IMPORT_RE = re.compile(
    r"^(?:"
    r"from\s+\.{0,2}operation_timings\s+import\s+(?:record_event|record_from_log)(?:\s+as\s+\w+)?|"
    r"import\s*\{\s*recordTimingEvent\s*\}\s*from\s*[\"'][^\"']*timings\.mjs[\"']\s*;?|"
    r"from\s+[\"'][^\"']*timings\.mjs[\"']\s+import\s*\{\s*recordTimingEvent\s*\}\s*;?|"
    r"import\s+time\b.*operation-timings"
    r")$"
)
_TIMING_ASSIGNMENT_RE = re.compile(
    r"^(?:(?:const|let)\s+)?(?:"
    r"timingStarted|timingMethod|timingOutcome|pathDigest|reuseStarted|timed_kind|"
    r"submit_started|fetch_started|retry_started|attempt_started|post_started"
    r")\s*="
)
_TIMING_EXACT_ASSIGNMENT_RE = re.compile(
    r"^(?:resumed\s*=\s*bool\(existing\.get\([\"']job_id[\"']\)\)|"
    r"started\s*=\s*time\.monotonic\(\))$"
)
_TIMING_STRUCTURAL_LINE = re.compile(
    r"^(?:try:|try\s*\{|finally:|finally\s*\{|"
    r"\}\s*(?:catch\s*\([^)]*\)\s*\{|finally\s*\{)?|"
    r"catch\s*\([^)]*\)\s*\{|"
    r"except\s+(?:Exception|ValueError)(?:\s+as\s+\w+)?:|pass)$"
)
_STRING_RE = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")


def _balance_delta(line: str) -> int:
    clean = _STRING_RE.sub("", line)
    return sum(clean.count(ch) for ch in "({[") - sum(clean.count(ch) for ch in ")}]")


def _timing_patch_is_pure(patch: str) -> bool:
    """Accept only insertion-only hunks made of unambiguous logging lines."""
    added: list[str] = []
    has_logging = False
    in_hunk = False
    for raw in patch.split("\n"):
        if raw.startswith("diff --git "):
            in_hunk = False
            continue
        if raw.startswith("@@ "):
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
        if raw.startswith("+"):
            if not in_hunk:
                return False
            added.append(raw[1:])
    if not added:
        return False
    depth = 0
    for part in added:
        body = part.strip()
        if depth > 0:
            depth = max(0, depth + _balance_delta(part))
            continue
        if not body or body.startswith(("#", "//", "/*", "*")):
            continue
        if _LOGGING_IMPORT_RE.match(body):
            has_logging = True
            continue
        if _LOGGING_CALL_RE.search(body):
            has_logging = True
            depth = max(0, _balance_delta(part))
            continue
        if (_TIMING_ASSIGNMENT_RE.match(body)
                or _TIMING_EXACT_ASSIGNMENT_RE.match(body)):
            continue
        if _TIMING_STRUCTURAL_LINE.match(body):
            continue
        return False
    return has_logging and depth == 0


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
            if _timing_patch_is_pure(patch):
                qualified.add(rel)
    return qualified
