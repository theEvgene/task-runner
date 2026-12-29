#!/usr/bin/env python3
"""Selection rules and dependency graph construction for affected tests."""

from __future__ import annotations

import re
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable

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
from affected_tests_heavy import (  # noqa: E402
    GITLAB_STARTUP_INPUTS, HEAVY_CHECKS, _JIRA_LAUNCHER, heavy_check_applies,
)
from affected_tests_timing import _TIMING_DOCS, _TIMING_SUITE_FILE, _timing_only_paths  # noqa: E402

# Both fixtures use scriptPath to request, export and import a base.
_FRESH_BASE_PROGRAMS = {
    "scripts/fresh_base/request-base.mjs",
    "scripts/fresh_base/import-base.mjs",
    "scripts/fresh_base/lenovo-base-export.mjs",
}

RUNTIME_INPUTS = {
    "tests/fresh_base/helpers.mjs": {"scripts/lan_bridge/lan_bridge.py"},
    "tests/fresh_base/fresh-base.test.mjs": _FRESH_BASE_PROGRAMS | {
        "scripts/fresh_base/create-worktree.mjs",
    },
    "tests/fresh_base/movement.test.mjs": _FRESH_BASE_PROGRAMS | {
        "scripts/fresh_base/request-tip.mjs",
        "scripts/fresh_base/lenovo-tip-read.mjs",
        "scripts/fresh_base/preflight.mjs",
    },
    "tests/affected_tests/test_selector_minimal.py": GITLAB_STARTUP_INPUTS,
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
    "tests/affected_tests/test_affected_tests.py": {
        "package.json", "scripts/affected-tests.mjs",
    },
    "tests/affected_tests/test_operation_timing_selection.py": {
        "scripts/affected_tests.py",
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
_T_JIRA_BRIDGE_MANIFEST_TEST = "tests/two_host_rollout/t-jira-bridge-manifest.test.mjs"
_T_JIRA_PACKAGE_TESTS = frozenset({
    "tests/jira_protocol_skills/skill-contract.test.mjs",
    "tests/jira_protocol_skills/legacy-migration.test.mjs",
    _T_JIRA_BRIDGE_MANIFEST_TEST,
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
    # The isolated startup probe stops before lazy command dispatch.
    "tests/affected_tests/test_selector_minimal.py": GITLAB_STARTUP_INPUTS,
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


_FLEET_TEST = re.compile(r"evals/fleet/test_[^/]*\.py")


def _fleet_input(path: str) -> bool:
    # Fleet loads fixtures by computed name and imports sibling modules.
    return (path.startswith("evals/fleet/") and path.endswith((".py", ".json", ".md"))
            and not Path(path).match("test_*.py"))


def _build_graph(
    root: Path,
    *,
    virtual_files: list[str] | None = None,
    targets: set[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], set[str], dict[str, set[str]]]:
    mod_map, leaf_map, files, disk_files = _index_repo_files(root, virtual_files=virtual_files)
    all_set = set(files)
    fleet_inputs = {path for path in files if _fleet_input(path)}
    jira_package_inputs = {
        path for path in all_set
        if _T_JIRA_ROOT_MODULE.fullmatch(path)
        or _T_JIRA_PROTOCOL_MODULE.fullmatch(path)
        or path in _T_JIRA_PACKAGE_FIXED
    }
    forward: dict[str, set[str]] = {f: set() for f in files}
    reverse: dict[str, set[str]] = defaultdict(set)
    direct_reverse: dict[str, set[str]] = defaultdict(set)
    bindings_cache: dict[str, dict[str, str]] = {}

    # Preserve the full module index for import resolution. In the hook only
    # paths reachable from a candidate can lie on a route back to that test.
    # Add reverse edges only when the consuming file is visited below.
    _pair_same_stem(files, all_set, forward, defaultdict(set))
    pending = deque(files if targets is None else sorted(targets))
    seen = set()
    while pending:
        rel = pending.popleft()
        if rel in seen or rel not in disk_files:
            continue
        seen.add(rel)
        direct_hubs: set[str] = set()
        if rel.startswith("evals/fleet/"):
            # Quoted repository paths in eval scenarios are inert test data.
            deps = fleet_inputs.copy() if _FLEET_TEST.fullmatch(rel) else set()
        elif rel == RUNBOOK_TEST:
            deps = _runbook_inputs(root, all_set - disk_files) & all_set
        elif rel.endswith(".py"):
            deps = _resolve_py_imports(
                rel, root, mod_map, leaf_map, all_set,
                bindings_cache=bindings_cache, direct_hubs=direct_hubs,
            )
        elif rel.endswith((".js", ".mjs")):
            deps = _resolve_js_imports(rel, root, all_set)
        else:
            deps = set()
        deps.update(RUNTIME_INPUTS.get(rel, set()) & all_set)
        if rel in _T_JIRA_PACKAGE_TESTS:
            deps.update(jira_package_inputs)
        deps.update(TEXT_INPUTS.get(rel, set()) & all_set)
        deps.discard(rel)
        deps.update(forward[rel])
        if targets is not None:
            pending.extend(sorted((deps | direct_hubs) - seen))
        forward[rel] = deps
        for d in deps:
            reverse[d].add(rel)
        for hub in direct_hubs:
            direct_reverse[hub].add(rel)

    return forward, reverse, files, disk_files, direct_reverse


def _suite_for_test_file(rel: str) -> dict[str, Any] | None:
    if _FLEET_TEST.fullmatch(rel):
        return {"id": "evals/fleet", "runner": "python", "target": "evals/fleet", "tier": "fast-unit"}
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
    groups = {}
    runners = defaultdict(set)
    for rel in files:
        if disk_files is not None and rel not in disk_files:
            continue
        s = _suite_for_test_file(rel)
        if s:
            runners[s["id"]].add(s["runner"])
            entry = groups.setdefault((s["id"], s["runner"]), {**s, "all_test_files": []})
            if rel not in entry["all_test_files"]:
                entry["all_test_files"].append(rel)
    suites = {}
    for (area, runner), entry in groups.items():
        sid = area if len(runners[area]) == 1 else f"{area}:{runner}"
        suites[sid] = {**entry, "id": sid}
    return suites


def select_affected(
    root: Path,
    changed_files: list[str],
    *,
    select_all: bool = False,
    include_heavy: bool = False,
    base: str | None = None,
    head: str | None = None,
    staged_targets: set[str] | None = None,
    input_filter: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Compute affected fast-unit suites via transitive reverse-dependency traversal."""
    normalized_changed = [_normalize_rel(f) for f in changed_files if f and f.strip()]
    if staged_targets is None:
        forward, reverse, files, disk_files, direct_reverse = _build_graph(
            root, virtual_files=normalized_changed)
    else:
        forward, reverse, files, disk_files, direct_reverse = _build_graph(
            root, targets=staged_targets)
        if input_filter is None:
            raise ValueError("Staged selection requires a non-test input filter")
        # Timing-only selection can bypass ordinary graph edges.
        from affected_tests_timing import _TIMING_DEDICATED, _TIMING_HOOKS
        starts = set(reverse) | set(direct_reverse)
        if _TIMING_SUITE_FILE in staged_targets:
            starts.update(_TIMING_DEDICATED | _TIMING_HOOKS)
        normalized_changed = sorted(p for p in starts & disk_files if input_filter(p))
    suites_catalog = _all_suites(files, disk_files=disk_files)

    by_file = {path: suite for suite in suites_catalog.values() for path in suite["all_test_files"]}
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
            suite = by_file.get(_TIMING_SUITE_FILE)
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
            queue: deque[tuple[str, list[str], tuple[tuple[str, ...], ...], bool]] = deque(
                [(start, [start], (), True)])
            visited: set[tuple[str, tuple[tuple[str, ...], ...], bool]] = {(start, (), True)}
            while queue:
                cur, chain, required_commands, follow_direct = queue.popleft()
                suite = by_file.get(cur)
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
                dependents = set(reverse.get(cur, set()))
                direct_dependents = direct_reverse.get(cur, set()) if follow_direct else set()
                dependents.update(direct_dependents)
                for nxt in sorted(dependents):
                    edge_command = dispatch.get((nxt, cur))
                    next_required = required_commands
                    if edge_command:
                        requirement = tuple(sorted(set(command_alternatives(edge_command))))
                        if requirement not in next_required:
                            next_required = tuple(sorted((*required_commands, requirement)))
                    next_follow_direct = follow_direct and nxt in direct_dependents
                    state = (nxt, next_required, next_follow_direct)
                    if state not in visited:
                        visited.add(state)
                        queue.append((nxt, [*chain, nxt], next_required, next_follow_direct))
        for entry in selected_suites.values():
            entry["test_files"].sort()

    heavy_selected = [
        h for h in HEAVY_CHECKS
        if include_heavy
        and h["tier"] == "heavy"
        and heavy_check_applies(h, normalized_changed, select_all=select_all)
    ]
    heavy_skipped = [h for h in HEAVY_CHECKS if h not in heavy_selected]

    return {
        "schema": "affected-tests/1",
        "default_tier": "fast-unit",
        "changed_files": normalized_changed,
        "selected_suites": [selected_suites[k] for k in sorted(selected_suites)],
        "selected_heavy_checks": heavy_selected,
        "skipped_heavy_checks": heavy_skipped,
    }
