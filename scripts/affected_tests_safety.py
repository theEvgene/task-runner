"""Execution-only checks for affected-test plans."""

import ast
import re
from pathlib import Path

from affected_tests_graph import _index_repo_files
from affected_tests_selection import _suite_for_test_file


def execution_problem(root, plan, explicit_all):
    suites = plan["selected_suites"]
    if not suites:
        return "No tests selected. Inspect the changed paths and dependency mappings."
    if explicit_all:
        return None

    reasons = {reason.split(" -> ", 1)[0] for suite in suites for reason in suite.get("reasons", [])}
    unmapped = sorted(set(plan.get("changed_files", [])) - reasons)
    if unmapped:
        return f"Unmapped inputs: {unmapped!r}. Check dependencies before running."

    selected = {path for suite in suites for path in suite.get("test_files", [])}
    # Naming one exact test cannot expand the run, even in a one-file fixture.
    if selected and not (len(selected) == 1 and selected == set(plan.get("changed_files", []))):
        disk = _index_repo_files(root)[3]
        if all(path in selected for path in disk if _suite_for_test_file(path)):
            return "Selection covers all tests. Review with --dry-run or authorize with --all."
    return None


def node_has_tests(root, files, output):
    # Node reports an empty module as one synthetic passing test named after its file.
    wrappers = {root / path for path in files}
    names = re.findall(r"^ok \d+ - (.+)$", output, re.MULTILINE)
    return bool(names) and all(root / Path(name) not in wrappers for name in names)


def needs_pytest(path):
    """Inspect module-level functions without importing test code."""
    try:
        module = ast.parse(path.read_bytes(), filename=str(path))
    except SyntaxError:
        # Let the runner report the collection failure.
        return True
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
        for node in module.body
    )

# Run in the selected interpreter. Collection alone must not count as execution.
PYTEST_RUNNER = """
import sys
from pathlib import Path
import pytest

files = sys.argv[1:]
pending = {Path(path).resolve() for path in files}

class Execution:
    def pytest_runtest_makereport(self, item, call):
        if call.when == 'call':
            pending.discard(item.path.resolve())

status = pytest.main(['-q', '-o', 'addopts=', '--', *files], plugins=[Execution()])
if not status and pending:
    print('No tests executed in:', *sorted(pending), file=sys.stderr)
    status = 5
sys.exit(status)
"""
