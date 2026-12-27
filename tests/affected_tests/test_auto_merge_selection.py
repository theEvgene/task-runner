"""Selection contracts for auto-merge selector guards."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402


class AutoMergeSpecFixtureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path, content in {
            "scripts/t_gitlab/__init__.py": "",
            "scripts/t_gitlab/auto_merge_spec.py": (
                "AUTO_MERGE_ACTIONS = ('enable',)\n"
                "AUTO_MERGE_SPEC = {'name': 'auto-merge', 'options': []}\n"
            ),
            "scripts/t_gitlab/spec.py": (
                "from .auto_merge_spec import AUTO_MERGE_ACTIONS, AUTO_MERGE_SPEC\n"
                "COMMAND_SPECS = [AUTO_MERGE_SPEC]\n"
            ),
            "scripts/t_gitlab/cli.py": (
                "from .spec import COMMAND_SPECS\n"
                "def main(argv): return COMMAND_SPECS if argv and argv[0] == 'auto-merge' else []\n"
            ),
            "tests/t_gitlab/test_auto_merge_command.py": (
                "from t_gitlab.cli import main\n"
                "def run(): return main(['auto-merge'])\n"
            ),
            "tests/t_gitlab/test_spec_surface.py": (
                "from t_gitlab.spec import COMMAND_SPECS\n"
                "def run(): return len(COMMAND_SPECS)\n"
            ),
            "tests/t_gitlab/test_other_command.py": (
                "from t_gitlab.cli import main\n"
                "def run(): return main(['overview'])\n"
            ),
        }.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def test_auto_merge_spec_keeps_command_and_spec_surface_consumers(self):
        plan = select_affected(self.root, ["scripts/t_gitlab/auto_merge_spec.py"])
        selected = {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }
        self.assertEqual(
            selected,
            {
                "tests/t_gitlab/test_auto_merge_command.py",
                "tests/t_gitlab/test_spec_surface.py",
            },
        )


class RealRepoAutoMergeSelectionTests(unittest.TestCase):
    def selected(self, path: str) -> set[str]:
        plan = select_affected(ROOT, [path])
        return {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }

    def test_auto_reconcile_selects_only_auto_merge_resume_consumers(self):
        self.assertEqual(
            self.selected("scripts/t_gitlab/auto_reconcile.py"),
            {
                # cli_exec imports cli_resume before command dispatch.
                "tests/affected_tests/test_selector_minimal.py",
                "tests/t_gitlab/test_auto_cli_recovery.py",
                "tests/t_gitlab/test_auto_redaction.py",
                "tests/t_gitlab/test_auto_resume.py",
            },
        )

    def test_auto_lock_keeps_mr_lock_consumers_and_drops_unrelated_tests(self):
        selected = self.selected("scripts/t_gitlab/auto_lock.py")
        self.assertTrue({
            "tests/t_gitlab/test_auto_lock_priority.py",
            "tests/t_gitlab/test_auto_merge_cli.py",
            "tests/t_gitlab/test_auto_storage.py",
            "tests/t_gitlab/test_mr_and_review_flows.py",
            "tests/t_gitlab/test_transfer_review_plan.py",
        } <= selected)
        self.assertTrue({
            "tests/t_gitlab/test_pipeline_verify.py",
            "tests/t_gitlab/test_profile_validation.py",
            "tests/t_gitlab/test_search_cli.py",
            "tests/t_gitlab/test_validate_commit_replay.py",
            "tests/t_git/test_cli.py",
            "tests/t_git/test_stack_cli.py",
        }.isdisjoint(selected))

    def test_auto_merge_spec_keeps_auto_merge_spec_help_and_search_consumers(self):
        selected = self.selected("scripts/t_gitlab/auto_merge_spec.py")
        self.assertTrue({
            "tests/t_gitlab/test_auto_cli_recovery.py",
            "tests/t_gitlab/test_auto_invalid_plan.py",
            "tests/t_gitlab/test_auto_merge_cli.py",
            "tests/t_gitlab/test_auto_redaction.py",
            "tests/t_gitlab/test_auto_resume.py",
            "tests/t_gitlab/test_agent_routing_and_fail_closed.py",
            "tests/t_gitlab/test_fixes_and_bridge.py",
            "tests/t_gitlab/test_intent_search.py",
            "tests/t_gitlab/test_search_cli.py",
            "tests/t_gitlab/test_slice_discussions_reply.py",
            "tests/t_gitlab/test_three_axis_discover.py",
        } <= selected)
        self.assertTrue({
            "tests/t_gitlab/test_bridge_ci_monitor.py",
            "tests/t_gitlab/test_pipeline_verify.py",
            "tests/t_gitlab/test_profile_validation.py",
            "tests/t_gitlab/test_source_identity.py",
            "tests/t_gitlab/test_transfer_review_plan.py",
            "tests/t_gitlab/test_validate_commit_replay.py",
            "tests/t_git/test_pair_branch_dispatch.py",
            "tests/t_git/test_stack_publish.py",
        }.isdisjoint(selected))

    def test_workflows_and_search_guards_drop_shared_cli_leak(self):
        workflows = self.selected("scripts/t_gitlab/workflows.py")
        self.assertTrue({
            "tests/t_gitlab/test_agent_routing_and_fail_closed.py",
            "tests/t_gitlab/test_auto_merge_cli.py",
            "tests/t_gitlab/test_fixes_and_bridge.py",
            "tests/t_gitlab/test_slice_discussions_reply.py",
            "tests/t_gitlab/test_three_axis_discover.py",
        } <= workflows)
        self.assertTrue({
            "tests/epic_batch/test_mr_contract.py",
            "tests/t_gitlab/test_bridge_ci_monitor.py",
            "tests/t_gitlab/test_pipeline_verify.py",
            "tests/t_gitlab/test_validate_commit_replay.py",
        }.isdisjoint(workflows))

        intent = self.selected("scripts/t_gitlab/intent_search.py")
        self.assertTrue({
            "tests/t_gitlab/test_intent_search.py",
            "tests/t_gitlab/test_search_cli.py",
        } <= intent)
        self.assertTrue({
            "tests/epic_batch/test_mr_contract.py",
            "tests/t_gitlab/test_pipeline_verify.py",
            "tests/t_git/test_cli.py",
        }.isdisjoint(intent))


if __name__ == "__main__":
    unittest.main()
