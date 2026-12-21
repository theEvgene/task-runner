#!/usr/bin/env python3
"""Dependency-aware affected-test selector (default: fast unit checks only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from affected_tests_dispatch import (  # noqa: E402
    active_command_dispatch,
    command_alternatives,
    make_command_filter,
)
from affected_tests_graph import (  # noqa: E402
    _index_repo_files,
    _normalize_rel,
    _resolve_js_imports,
    _resolve_py_imports,
)
from affected_tests_graph_helpers import _pair_same_stem  # noqa: E402
from affected_tests_git import (  # noqa: E402
    changed_diff as _git_changed_diff,
    changed_files as _git_changed_files,
)

HEAVY_CHECKS: list[dict[str, str]] = [
    {
        "id": "token-guard",
        "tier": "heavy",
        "command": "node scripts/check-file-tokens.mjs",
        "uncovered_risk": "Fast unit tests do not measure file byte/token size and cannot catch files exceeding the 5,500-token pre-commit ceiling.",
    },
    {
        "id": "lint-staged",
        "tier": "heavy",
        "command": "npx lint-staged",
        "uncovered_risk": "Fast unit tests do not verify formatting or prettier rules enforced by the Husky pre-commit hook.",
    },
    {
        "id": "evals",
        "tier": "heavy",
        "command": "python scripts/t-gitlab.py eval",
        "uncovered_risk": "Isolated unit fixtures test component contracts, whereas standalone evals score end-to-end multi-step agent CLI journeys and detect baseline pass-rate regressions.",
    },
    {
        "id": "live-lenovo",
        "tier": "manual-live",
        "command": "manager-owned live acceptance via Lenovo signed queue + test GitLab MR",
        "uncovered_risk": "Offline API doubles cannot verify live corporate GitLab server behavior, permission boundaries, or real Lenovo dp glab + SMB queue transport.",
    },
]

_JIRA_LAUNCHER = "scripts/t-jira.mjs"

# Timing instrumentation is passive/additive and is proved by the dedicated
# root contract test. Pure timing changes must not fan out to every transitive
# consumer of logging/CLI modules. Existing shared files qualify only when
# every changed diff hunk carries a timing marker; mixed/unrelated edits fall
# back to the normal dependency graph.
_TIMING_DEDICATED = frozenset({
    "scripts/operation_timings.py",
    "scripts/t-timings.py",
    "scripts/t_jira/timings.mjs",
    "tests/test_operation_timings.py",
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
_TIMING_STRONG_MARKER = re.compile(
    r"operation_timings|operation-timings|record_event|record_from_log|"
    r"recordTimingEvent|_record_timing|stage_timings|_same_clock_mark|"
    r"timingStarted|timingOutcome|timed_kind|fetch_started|submit_started|"
    r"retry_started|attempt_started|attempt_outcome|post_started|post_outcome|"
    r"reuseStarted|result_job_id|started = time\.monotonic|"
    r"result\s*=\s*run_fn|resumed\s*=\s*bool\(existing\.get\([\"']job_id[\"']\)\)"
)
_TIMING_LINE_MARKER = re.compile(
    r"operation_timings|operation-timings|record_event|record_from_log|"
    r"recordTimingEvent|_record_timing|stage_timings|_same_clock_mark|"
    r"timingStarted|timingOutcome|timingMethod|pathDigest|timed_kind|"
    r"fetch_started|submit_started|retry_started|attempt_started|"
    r"attempt_outcome|post_started|post_outcome|reuseStarted|result_job_id|"
    r"\b(?:op_id|action_type|stage|tool|host|started_at|duration_ms|outcome|"
    r"resource_key|job_id|recovered|recovered_from)\s*[:=]|"
    r"[\"']?(?:resumed|recovered_from)[\"']?\s*[:=]|"
    r"resumed\s*=\s*bool\(existing\.get\([\"']job_id[\"']\)\)|"
    r"result\s*=\s*run_fn|return result|return run_fn\(|"
    r"return await this\._requestImpl|async request\(|async _requestImpl|"
    r"T_OPERATION_HOST|run_fn\(|throw error;|"
    r"exec_s|queue_s|delivery_s|finished_at|UNKNOWN|worker marks|"
    r"same-clock|queue/exec/delivery|queue/delivery|epoch seconds|"
    r"numeric mark|ISO-8601|started\s*=|finished\s*=|finished >= started|"
    r"and finished >= started|isinstance\(.*(?:started|finished|value)|float\(|"
    r"value\.strip|text\.replace|\.isdigit\(\)|from datetime|"
    r"parsed =|parsed\.|\.timestamp\(\)|except ValueError|"
    r"if started is not None|note.*(?:worker marks|same-clock)|"
    r"Split queue/exec/delivery|Worker marks|protocol; unless both|"
    r"are reported as|strings from the Lenovo|on the same clock|"
    r"Lenovo exec|queue_wait remains unknown|"
    r"method_idx|argv\[:3\]|--method|dp-glab|"
    r"path = next\(|a\.startswith\(\"/\"\)|result\.returncode|"
    r"time\.monotonic|time\.time\(\)|Date\.now\(\)|new Date\(|"
    r"createHash\(\"sha256\"\)|\.update\(String\(args\.path|"
    r"\.digest\(\"hex\"\)|\.slice\(0, 16\)|"
    r"error\?\.transportError|TimeoutError|\"timeout\"|\"error\";|"
    r"if isinstance\(payload, dict\)|for holder_name in|holder = payload|"
    r"if not result_job_id|\.get\(\"jobId\"\)|\.get\(\"job_id\"\)|"
    r"job_id=result_job_id|_log_args|log_path=log_path"
)
_TIMING_STRUCTURAL_LINE = re.compile(
    r"^(?:try:?\s*\{?|finally:?\s*\{?|pass|return(?: None| result)?;?|"
    r"\}?\)?;?|\} finally \{|\} catch \(error\) \{|catch \(error\) \{|"
    r"except (?:Exception|ValueError|\([^)]*\)):|"
    r"def _same_clock_mark\(value\):$|\"\"\".*\"\"\"|"
    r"from datetime import datetime, timezone)$"
)


def _timing_patch_is_pure(patch: str) -> bool:
    changed_lines: list[str] = []
    has_strong = False
    for line in patch.splitlines():
        if line.startswith("@@"):
            has_strong = has_strong or bool(_TIMING_STRONG_MARKER.search(line))
        elif line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            changed_lines.append(body)
            has_strong = has_strong or bool(_TIMING_STRONG_MARKER.search(body))
        elif line.startswith("-") and not line.startswith("---"):
            body = line[1:]
            changed_lines.append(body)
            has_strong = has_strong or bool(_TIMING_STRONG_MARKER.search(body))
    if not changed_lines or not has_strong:
        return False
    for part in changed_lines:
        body = part.strip()
        if not body:
            continue
        if not (_TIMING_LINE_MARKER.search(body)
                or _TIMING_STRUCTURAL_LINE.match(body)):
            return False
    return True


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

# Dynamic imports in the isolated child are invisible to static AST traversal.
RUNTIME_INPUTS = {
    # Launcher/transport boundary fixture; no session loader or Jira credential.
    "tests/lan_bridge/test_t_jira_bridge_transport.py": {
        "skills/t-jira/scripts/resolve.ps1",
        "scripts/t-jira-bridge.mjs",
    },
    "tests/mirror_mr/test_production_transport_import.py": {
        "scripts/mirror_mr/lenovo_mr_export.py",
        "scripts/mirror_mr/lenovo_mr_history_export.py",
        "scripts/t_gitlab/gitlab_client.py",
    },
    # Symlinks the installed skill and executes its PowerShell/cmd launchers.
    "tests/t_gitlab/test_three_axis_discover.py": {
        "skills/t-gitlab/scripts/resolve.ps1",
        "skills/t-gitlab/t-gitlab.cmd",
    },
    # Direct copies only. _T_JIRA_COPY_FIXTURES excludes transitive imports.
    "tests/two_host_rollout/lenovo-revision-marker.test.mjs": {
        _JIRA_LAUNCHER, "scripts/t-jira-otpauth-vendor.mjs",
    },
}

# Paths appear in fixtures/quoted commands, not consumed; other edges still apply.
_HOST_APPLIER = "scripts/two_host_rollout/apply-host.mjs"
_OBSERVER_LIVE_IMPORTS = {"scripts/t_gitlab/gitlab_client.py", "scripts/t_gitlab/models.py"}
FIXTURE_INPUTS = {
    # #222: fake launcher path/argv only, not file bytes.
    "tests/two_host_rollout/worker-handoff.test.mjs": {"scripts/lenovo_worker/rollout_handoff.py"},
    "tests/lenovo_worker/test_desktop_worker.py": {
        "scripts/lenovo_worker/Start-Worker.bat", "scripts/lenovo_worker/Launch-Worker.bat",
    },
    "tests/lan_bridge/test_producer_timeout_contract.py": _OBSERVER_LIVE_IMPORTS,
    "tests/pipeline_observer/test_cli_e2e.py": _OBSERVER_LIVE_IMPORTS,
    "tests/pipeline_observer/test_worker.py": _OBSERVER_LIVE_IMPORTS,
    "tests/pipeline_observer/test_readback.py": _OBSERVER_LIVE_IMPORTS,
    "tests/two_host_rollout/diagnose-checkouts.test.mjs": {_JIRA_LAUNCHER},
    "tests/two_host_rollout/diagnose-host-role.test.mjs": {_JIRA_LAUNCHER},
    "tests/two_host_rollout/dual-scenario.test.mjs": {_JIRA_LAUNCHER},
    "tests/two_host_rollout/dual-lib.test.mjs": {_HOST_APPLIER},
    "tests/two_host_rollout/collect-result.test.mjs": {_HOST_APPLIER},
    "tests/two_host_rollout/rollout-scenario.test.mjs": {_HOST_APPLIER},
    "tests/mirror_mr/test_mirror_mr_real_cli.py": {"scripts/t_gitlab/gitlab_client.py"},
    "tests/t_gitlab/test_agent_routing_and_fail_closed.py": {
        "docs/lan-bridge.md", "docs/dell-lan.md", "docs/dell-lan-standalone.md",
        "docs/mirror-mr.md", "skills/mirror-mr/SKILL.md",
    },
    # Inert fixture data, not read from checkout; hook and guard files are real inputs copied/executed.
    "tests/lenovo_guard/test_hook.py": {
        "docs/runbook.md", "tests/lenovo_guard/test_guard.py",
    },
    # #231: epic_read tests assert the remote worker command path string; they
    # consume epic_read.py, not epic_batch.py bytes.
    "tests/epic_read/test_epic_read.py": {"scripts/epic_batch.py"},
}

# Operator-page tests check linked paths exist and read these as text only.
TEXT_INPUTS = {
    "tests/start_here/test_start_here.py": {
        "AGENTS.md", "docs/start-here.md", "scripts/readiness/check.py",
        "scripts/lenovo_worker/launch.py", "scripts/lenovo_worker/reasons.py",
    },
}

# Package tests enumerate real runtime files at runtime; mirror package
# membership predicates (not broad wildcards). Deleted paths count too.
_T_JIRA_ROOT_MODULE = re.compile(r"scripts/t-jira[^/]*\.mjs\Z")
_T_JIRA_PROTOCOL_MODULE = re.compile(r"scripts/jira_protocol/[^/]+\.mjs\Z")
# Direct bridge runtime modules; copy fixtures need not inherit them.
_T_JIRA_BRIDGE_MODULE = re.compile(r"scripts/t_jira/[^/]+\.(?:mjs|py)\Z")
_T_JIRA_PACKAGE_TESTS = frozenset({
    "tests/jira_protocol_skills/skill-contract.test.mjs",
    "tests/jira_protocol_skills/legacy-migration.test.mjs",
    "tests/two_host_rollout/t-jira-bridge-manifest.test.mjs",
})
_T_JIRA_PACKAGE_FIXED = frozenset({
    "skills/t-jira/SKILL.md",
    "skills/t-jira/scripts/resolve.ps1",
})
# Fixture checkouts from explicit/stub files: inputs are copied bytes, not CLI import closure.
_T_JIRA_COPY_FIXTURES = frozenset({
    "tests/two_host_rollout/apply-host.test.mjs",
    "tests/two_host_rollout/apply-host-skills.test.mjs",
    "tests/two_host_rollout/diagnose-checkouts.test.mjs",
    "tests/two_host_rollout/diagnose-host-role.test.mjs",
    "tests/two_host_rollout/dual-scenario.test.mjs",
    "tests/two_host_rollout/lenovo-revision-marker.test.mjs",
})
_T_JIRA_TLS_TEXT_TEST = "tests/jira_protocol_skills/system-ca.test.mjs"

RUNBOOK_TEST = "tests/runbook/test_runbook.py"


def _runbook_inputs(root: Path, deleted: set[str]) -> set[str]:
    # The fixture map names test methods whose source the runbook test opens.
    # Other links in the document are checked only for existence.
    inputs = {"docs/runbook.md", "AGENTS.md", "scripts/lenovo_worker/launch.py",
              "scripts/lenovo_worker/reasons.py", "scripts/readiness/check.py",
              "scripts/readiness/selected_model.py", "scripts/dell_lan/lenovo_remote.py",
              "scripts/lan_bridge/lan_bridge.py"}
    doc = root / "docs/runbook.md"
    if doc.is_file():
        text = doc.read_text(encoding="utf-8-sig")
        inputs.update(re.findall(r"`(tests/[\w./-]+\.py)::", text))
        links = {path.rstrip("./") for path in re.findall(r"(?:scripts|tests|docs|skills)/[\w./-]+", text)}
        inputs.update(deleted & links)
    return inputs


def _is_t_jira_code_module(path: str) -> bool:
    return bool(
        _T_JIRA_ROOT_MODULE.fullmatch(path)
        or _T_JIRA_PROTOCOL_MODULE.fullmatch(path)
        or _T_JIRA_BRIDGE_MODULE.fullmatch(path)
    )


# Text-read tests: direct changes select them, but transitive imports do not propagate.
DIRECT_READ_INPUTS = {
    "tests/lenovo_hosted_scripts/bridge-route.test.mjs": {
        "scripts/jira_protocol/operations.mjs",
    },
}


def _consumed_path(test: str, chain: list[str], forward: dict[str, set[str]], disk: set[str]) -> list[str]:
    start = chain[0]
    if start == test:
        return chain
    if test in {RUNBOOK_TEST, _T_JIRA_TLS_TEXT_TEST}:
        return [start, test] if start in forward[test] else []
    if test in _T_JIRA_COPY_FIXTURES and _is_t_jira_code_module(start):
        if start in FIXTURE_INPUTS.get(test, set()):
            return []
        return [start, test] if start in forward[test] else []
    direct_reads = DIRECT_READ_INPUTS.get(test)
    if direct_reads and start not in direct_reads and any(
        dependency in direct_reads for dependency in chain[1:-1]
    ):
        return []
    if test in TEXT_INPUTS:
        if start in TEXT_INPUTS[test] or (start in forward[test] and start not in disk):
            return [start, test]
        return []
    substitutes = FIXTURE_INPUTS.get(test)
    if not substitutes or substitutes.isdisjoint(chain):
        return chain
    # The first reason found may cross the fixture while another real import
    # reaches the same change. Retain the shortest real reason, if one exists.
    pending = deque([[test]])
    seen = {test, *substitutes}
    while pending:
        route = pending.popleft()
        for dependency in sorted(forward.get(route[-1], set()) - seen):
            if dependency == start:
                return [start, *reversed(route)]
            seen.add(dependency)
            pending.append([*route, dependency])
    return []


def build_dependency_graph(
    root: Path,
    *,
    virtual_files: list[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], set[str]]:
    """Build forward (file -> deps) and reverse (dep -> dependents) dependency graphs."""
    mod_map, leaf_map, files, disk_files = _index_repo_files(root, virtual_files=virtual_files)
    all_set = set(files)
    jira_package_inputs = {
        path for path in all_set
        if _T_JIRA_ROOT_MODULE.fullmatch(path)
        or _T_JIRA_PROTOCOL_MODULE.fullmatch(path)
        or path in _T_JIRA_PACKAGE_FIXED
    }
    forward: dict[str, set[str]] = {f: set() for f in files}
    reverse: dict[str, set[str]] = defaultdict(set)

    for rel in files:
        if rel not in disk_files:
            continue
        if rel == RUNBOOK_TEST:
            deps = _runbook_inputs(root, all_set - disk_files) & all_set
        elif rel.endswith(".py"):
            deps = _resolve_py_imports(rel, root, mod_map, leaf_map, all_set)
        elif rel.endswith((".js", ".mjs")):
            deps = _resolve_js_imports(rel, root, all_set)
        else:
            deps = set()
        deps.update(RUNTIME_INPUTS.get(rel, set()) & all_set)
        if rel in _T_JIRA_PACKAGE_TESTS:
            deps.update(jira_package_inputs)
        deps.update(TEXT_INPUTS.get(rel, set()) & all_set)
        deps.discard(rel)
        forward[rel] = deps
        for d in deps:
            reverse[d].add(rel)

    # Wire selector metadata files cleanly
    for meta in (
        "scripts/affected_tests.py",
        "scripts/affected_tests_dispatch.py",
        "scripts/affected_tests_git.py",
        "scripts/affected_tests_graph.py",
        "scripts/affected_tests_graph_helpers.py",
        "scripts/affected-tests.mjs",
        "package.json",
    ):
        if meta in all_set:
            for t in files:
                if t.startswith("tests/affected_tests/") and t.endswith(".py"):
                    forward[t].add(meta)
                    reverse[meta].add(t)

    _pair_same_stem(files, all_set, forward, reverse)

    return forward, reverse, files, disk_files


def _suite_for_test_file(rel: str) -> dict[str, Any] | None:
    if not rel.startswith("tests/"):
        return None
    parts = rel.split("/")
    name = Path(rel).name
    if len(parts) == 2 and name.endswith(".test.mjs"):
        return {"id": rel, "runner": "node", "target": rel, "tier": "fast-unit"}
    if len(parts) == 2 and name.startswith("test_") and name.endswith(".py"):
        return {"id": rel, "runner": "python", "target": rel, "tier": "fast-unit"}
    if len(parts) >= 3:
        area = f"tests/{parts[1]}"
        if name.startswith("test_") and name.endswith(".py"):
            return {"id": area, "runner": "python", "target": area, "tier": "fast-unit"}
        if name.endswith(".test.mjs"):
            return {"id": area, "runner": "node", "target": area, "tier": "fast-unit"}
    return None


def _all_suites(files: list[str], disk_files: set[str] | None = None) -> dict[str, dict[str, Any]]:
    suites: dict[str, dict[str, Any]] = {}
    for rel in files:
        if disk_files is not None and rel not in disk_files:
            continue
        s = _suite_for_test_file(rel)
        if s:
            entry = suites.setdefault(s["id"], {**s, "all_test_files": []})
            if rel not in entry["all_test_files"]:
                entry["all_test_files"].append(rel)
    return suites


def select_affected(
    root: Path,
    changed_files: list[str],
    *,
    select_all: bool = False,
    include_heavy: bool = False,
    base: str | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    """Compute affected fast-unit suites via transitive reverse-dependency traversal."""
    normalized_changed = [_normalize_rel(f) for f in changed_files if f and f.strip()]
    forward, reverse, files, disk_files = build_dependency_graph(root, virtual_files=normalized_changed)
    suites_catalog = _all_suites(files, disk_files=disk_files)

    selected_suites: dict[str, dict[str, Any]] = {}

    if select_all:
        for sid, s in sorted(suites_catalog.items()):
            selected_suites[sid] = {
                "id": s["id"],
                "runner": s["runner"],
                "target": s["target"],
                "tier": s["tier"],
                "test_files": sorted(s.get("all_test_files") or []),
                "reasons": ["all_flag"],
            }
    else:
        dispatch = active_command_dispatch(root)
        commands_for_test = make_command_filter(root, forward, dispatch=dispatch)
        timing_only = _timing_only_paths(
            root, normalized_changed, base=base, head=head)
        for start in timing_only:
            if start in _TIMING_DOCS:
                continue
            suite = _suite_for_test_file(_TIMING_SUITE_FILE)
            base_suite = suites_catalog.get(suite["id"]) if suite else None
            if suite and base_suite:
                entry = selected_suites.setdefault(
                    suite["id"],
                    {
                        "id": base_suite["id"],
                        "runner": base_suite["runner"],
                        "target": base_suite["target"],
                        "tier": base_suite["tier"],
                        "test_files": [],
                        "reasons": [],
                    },
                )
                if (_TIMING_SUITE_FILE in base_suite.get("all_test_files", [])
                        and _TIMING_SUITE_FILE not in entry["test_files"]):
                    entry["test_files"].append(_TIMING_SUITE_FILE)
                reason = f"{start} -> timing-only change -> {_TIMING_SUITE_FILE}"
                if reason not in entry["reasons"]:
                    entry["reasons"].append(reason)
        for start in normalized_changed:
            if start in timing_only:
                continue
            queue: deque[tuple[str, list[str], tuple[tuple[str, ...], ...]]] = deque([(start, [start], ())])
            visited: set[tuple[str, tuple[tuple[str, ...], ...]]] = {(start, ())}
            while queue:
                cur, chain, required_commands = queue.popleft()
                suite = _suite_for_test_file(cur)
                reason_path = _consumed_path(cur, chain, forward, disk_files) if suite else []
                if (
                    reason_path and suite and cur in disk_files and suite["id"] in suites_catalog
                    and (
                        not required_commands
                        or all(
                            any(command in commands_for_test(cur) for command in alternatives)
                            for alternatives in required_commands
                        )
                    )
                ):
                    base = suites_catalog[suite["id"]]
                    entry = selected_suites.setdefault(
                        suite["id"],
                        {
                            "id": base["id"],
                            "runner": base["runner"],
                            "target": base["target"],
                            "tier": base["tier"],
                            "test_files": [],
                            "reasons": [],
                        },
                    )
                    if cur in base.get("all_test_files", []) and cur not in entry["test_files"]:
                        entry["test_files"].append(cur)
                    reason = " -> ".join(reason_path)
                    if reason not in entry["reasons"]:
                        entry["reasons"].append(reason)
                for nxt in sorted(reverse.get(cur, set())):
                    edge_command = dispatch.get((nxt, cur))
                    next_required = required_commands
                    if edge_command:
                        requirement = tuple(sorted(set(command_alternatives(edge_command))))
                        if requirement not in next_required:
                            next_required = tuple(sorted((*required_commands, requirement)))
                    state = (nxt, next_required)
                    if state not in visited:
                        visited.add(state)
                        queue.append((nxt, [*chain, nxt], next_required))
        for entry in selected_suites.values():
            entry["test_files"].sort()

    heavy_selected = [h for h in HEAVY_CHECKS if include_heavy and h["tier"] == "heavy"]
    heavy_skipped = [h for h in HEAVY_CHECKS if h not in heavy_selected]

    return {
        "schema": "affected-tests/1",
        "default_tier": "fast-unit",
        "changed_files": normalized_changed,
        "selected_suites": [selected_suites[k] for k in sorted(selected_suites)],
        "selected_heavy_checks": heavy_selected,
        "skipped_heavy_checks": heavy_skipped,
    }


def _default_node_exe() -> str:
    which = shutil.which("node")
    if which:
        return which
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        shim = Path(local_app) / "mise" / "shims" / "node.exe"
        if shim.is_file():
            return str(shim)
        installs = Path(local_app) / "mise" / "installs" / "node"
        if installs.is_dir():
            for cand in sorted(installs.glob("*/node.exe"), reverse=True):
                return str(cand)
    return "node"


def _run_suite(root: Path, suite: dict[str, Any], python_exe: str, node_exe: str) -> dict[str, Any]:
    test_files = [str(f) for f in (suite.get("test_files") or [])]
    if not test_files:
        return {"id": suite["id"], "runner": suite["runner"], "test_files": [],
                "exit_code": 2, "passed": False,
                "output_tail": "Refused empty test selection; no suite was expanded or executed."}
    missing = [path for path in test_files if not (root / path).is_file()]
    if missing:
        return {"id": suite["id"], "runner": suite["runner"], "test_files": test_files,
                "exit_code": 2, "passed": False,
                "output_tail": "Selected tests disappeared; recompute selection: " + repr(missing)}
    if suite["runner"] == "python":
        if len(test_files) == 1:
            parent = Path(test_files[0]).parent.as_posix()
            argv = [python_exe, "-m", "unittest", "discover", "-s", parent, "-p", Path(test_files[0]).name, "-v"]
        else:
            runner_code = (
                "import json, sys, unittest; from pathlib import Path; "
                "root, top = Path(sys.argv[1]), Path(sys.argv[1]) / sys.argv[2]; "
                "s = unittest.TestSuite([unittest.defaultTestLoader.discover(str((root / f).parent), pattern=Path(f).name, top_level_dir=str(top)) for f in json.loads(sys.argv[3])]); "
                "r = unittest.TextTestRunner(verbosity=2).run(s); sys.exit(0 if r.wasSuccessful() else 1)"
            )
            argv = [python_exe, "-c", runner_code, str(root), suite["target"], json.dumps(test_files)]
    else:
        argv = [node_exe, "--test", *test_files]
    proc = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return {
        "id": suite["id"],
        "runner": suite["runner"],
        "test_files": test_files,
        "exit_code": proc.returncode,
        "passed": proc.returncode == 0,
        "output_tail": "\n".join((proc.stdout + "\n" + proc.stderr).strip().splitlines()[-15:]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="affected_tests.py", description="Dependency-aware affected-test selector (fast unit default)")
    parser.add_argument("--files", nargs="*", help="Explicit list of changed repo-relative paths")
    parser.add_argument("--base", help="Base git revision")
    parser.add_argument("--head", help="Head git revision")
    parser.add_argument("--all", action="store_true", help="Select all fast-unit suites")
    parser.add_argument("--include-heavy", action="store_true", help="List additional non-default checks in the selection plan")
    parser.add_argument("--dry-run", action="store_true", help="Print selection plan only without running tests")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--node", default=_default_node_exe())
    args = parser.parse_args(argv)
    if bool(args.base) != bool(args.head):
        parser.error("--base and --head must be supplied together")

    root = args.root.resolve()
    changed = list(args.files) if args.files is not None else _git_changed_files(root, args.base, args.head)
    plan = select_affected(root, changed, select_all=bool(args.all), include_heavy=bool(args.include_heavy),
                           base=args.base, head=args.head)

    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2 if not args.json else None))
        return 0

    results = [_run_suite(root, s, args.python, args.node) for s in plan["selected_suites"]]
    all_ok = all(r["passed"] for r in results)
    summary = {**plan, "ok": all_ok, "results": results}
    print(json.dumps(summary, ensure_ascii=False, indent=2 if not args.json else None))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
