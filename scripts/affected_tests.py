#!/usr/bin/env python3
"""Dependency-aware affected-test selector (default: fast unit checks only)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from affected_tests_safety import PYTEST_RUNNER, execution_problem, needs_pytest, node_has_tests  # noqa: E402
from affected_tests_git import changed_files as _git_changed_files  # noqa: E402
from affected_tests_selection import (  # noqa: E402
    DIRECT_READ_INPUTS,
    FIXTURE_INPUTS,
    RUNBOOK_TEST,
    RUNTIME_INPUTS,
    TEXT_INPUTS,
    _T_JIRA_BRIDGE_MODULE,
    _T_JIRA_COPY_FIXTURES,
    _T_JIRA_PACKAGE_FIXED,
    _T_JIRA_PACKAGE_TESTS,
    _T_JIRA_PROTOCOL_MODULE,
    _T_JIRA_ROOT_MODULE,
    _T_JIRA_TLS_TEXT_TEST,
    _all_suites,
    _build_graph,
    _consumed_path,
    _is_t_jira_code_module,
    _runbook_inputs,
    _suite_for_test_file,
    select_affected,
)


def build_dependency_graph(
    root: Path,
    *,
    virtual_files: list[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], set[str]]:
    """Build forward (file -> deps) and reverse (dep -> dependents) dependency graphs."""
    forward, reverse, files, disk_files, _direct_reverse = _build_graph(root, virtual_files=virtual_files)
    return forward, reverse, files, disk_files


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


def _run_suite(root: Path, suite: dict[str, Any], python_exe: str, node_exe: str, *, strict_files=False) -> dict[str, Any]:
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
    env = None
    runner = suite["runner"]
    if runner == "python" and any(needs_pytest(root / path) for path in test_files):
        # pytest also collects TestCase methods. Give it each selected file exactly once.
        runner = "pytest"
        env = os.environ.copy()
        env.pop("PYTEST_ADDOPTS", None)
        argv = [python_exe, "-c", PYTEST_RUNNER, *test_files]
    elif runner == "python":
        code = (
            "import sys, unittest; "
            "loader = unittest.defaultTestLoader; "
            "s = unittest.TestSuite([loader.discover(start_dir=str(__import__('pathlib').Path(p).parent), "
            "pattern=__import__('pathlib').Path(p).name) for p in sys.argv[1:]]); "
            f"empty = [p for p, group in zip(sys.argv[1:], s) if {strict_files!r} and not group.countTestCases()]; "
            "empty and print('No tests discovered in:', *empty, file=sys.stderr); "
            "res = unittest.TextTestRunner(verbosity=2).run(s); "
            "sys.exit(1 if not res.wasSuccessful() else (5 if empty or res.testsRun == 0 else 0))"
        )
        argv = [python_exe, "-c", code, *test_files]
    else:
        argv = [node_exe, "--test", "--test-reporter=tap", *test_files]
    try:
        proc = subprocess.run(argv, cwd=str(root), env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=False)
    except OSError as error:
        return {"id": suite["id"], "runner": runner, "test_files": test_files,
                "exit_code": 2, "passed": False, "output_tail": f"Cannot start {runner}: {error}"}
    status = proc.returncode
    if status == 0 and suite["runner"] == "node" and not node_has_tests(root, test_files, proc.stdout):
        status = 5
    return {
        "id": suite["id"],
        "runner": runner,
        "test_files": test_files,
        "exit_code": status,
        "passed": status == 0,
        "output_tail": "\n".join((proc.stdout + "\n" + proc.stderr).strip().splitlines()[-15:]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False, prog="affected_tests.py", description="Dependency-aware affected-test selector (fast unit default)")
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
    changed = list(args.files) if args.files is not None else ([] if args.all else _git_changed_files(root, args.base, args.head))
    plan = select_affected(root, changed, select_all=bool(args.all), include_heavy=bool(args.include_heavy),
                           base=args.base, head=args.head)

    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=True, indent=2 if not args.json else None))
        return 0

    problem = execution_problem(root, plan, args.all)
    if problem:
        print(json.dumps({**plan, "ok": False, "results": [], "error": problem}, ensure_ascii=True))
        return 2

    selected_suites = plan["selected_suites"]
    max_workers = min(4, max(1, os.cpu_count() or 4))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        results = list(executor.map(lambda s: _run_suite(root, s, args.python, args.node, strict_files=True), selected_suites))
    all_ok = bool(results) and all(r["passed"] for r in results)
    summary = {**plan, "ok": all_ok, "results": results}
    print(json.dumps(summary, ensure_ascii=True, indent=2 if not args.json else None))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
