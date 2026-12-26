"""Minimal selector tests for narrowed fan-out and heavy suite gating."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected


def _heavy_names(plan: dict) -> set[str]:
    return {check["id"] for check in plan.get("selected_heavy_checks", [])}


def _selected_files(plan: dict) -> set[str]:
    return {
        path
        for suite in plan["selected_suites"]
        for path in suite["test_files"]
    }


class SelectorMinimalTests(unittest.TestCase):
    def test_evals_requires_t_gitlab_change(self) -> None:
        jira_plan = select_affected(
            ROOT, ["scripts/jira_protocol/route.mjs"], include_heavy=True
        )
        self.assertNotIn("evals", _heavy_names(jira_plan))

        gitlab_plan = select_affected(
            ROOT, ["scripts/t_gitlab/cli.py"], include_heavy=True
        )
        self.assertIn("evals", _heavy_names(gitlab_plan))

    def test_docs_routing_does_not_select_token_guard_or_evals(self) -> None:
        plan = select_affected(ROOT, ["docs/routing.md"], include_heavy=True)
        names = _heavy_names(plan)
        self.assertNotIn("token-guard", names)
        self.assertNotIn("evals", names)

    def test_jira_protocol_route_selects_route_tests(self) -> None:
        plan = select_affected(ROOT, ["scripts/jira_protocol/route.mjs"])
        files = _selected_files(plan)
        self.assertIn("tests/jira_protocol/jira-transition-route.test.mjs", files)


if __name__ == "__main__":
    unittest.main()
