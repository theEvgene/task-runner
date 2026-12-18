"""Selection contracts for command-guarded t-gitlab CLI dispatch edges."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402

TRANSFER_TARGETS = (
    "scripts/t_gitlab/transfer_review.py",
    "scripts/t_gitlab/transfer_review_exec.py",
    "scripts/t_gitlab/transfer_review_input.py",
    "scripts/t_gitlab/transfer_review_rules.py",
    "scripts/t_gitlab/transfer_review_matching.py",
    "scripts/t_gitlab/transfer_review_snapshot.py",
    "scripts/t_gitlab/transfer_review_evidence.py",
    "scripts/t_gitlab/transfer_review_reconcile.py",
)

COMMAND_TESTS = {
    "tests/t_gitlab/test_transfer_review_apply.py",
    "tests/t_gitlab/test_transfer_review_identity.py",
    "tests/t_gitlab/test_transfer_review_helper.py",
    "tests/t_gitlab/test_transfer_review_cli_string.py",
}
DIRECT_EVIDENCE_TEST = "tests/t_gitlab/test_transfer_review_direct_evidence.py"
DIRECT_INPUT_TEST = "tests/t_gitlab/test_transfer_review_direct_input.py"
AUTO_STORAGE_TEST = "tests/t_gitlab/test_auto_storage.py"
T_GIT_TEST = "tests/t_git/test_pair.py"
DOCS_ONLY_TEST = "tests/t_gitlab/test_transfer_review_docs_only.py"
AUTO_MERGE_TEST = "tests/t_gitlab/test_auto_merge_cli.py"


class GitlabCommandDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path, content in {
            "scripts/t_gitlab/__init__.py": "",
            "scripts/t_gitlab/models.py": "VALUE = 1\n",
            "scripts/t_gitlab/other.py": "from .models import VALUE\nOTHER = 1\n",
            "scripts/t_gitlab/transfer_review.py": (
                "from .models import VALUE\n"
                "from .transfer_review_input import load_review_input\n"
                "from .transfer_review_rules import classify_response\n"
                "from .transfer_review_matching import _norm\n"
            ),
            "scripts/t_gitlab/transfer_review_input.py": (
                "from .models import VALUE\n"
                "from .transfer_review_snapshot import INPUT_SCHEMA\n"
            ),
            "scripts/t_gitlab/transfer_review_snapshot.py": "from .models import VALUE\nINPUT_SCHEMA = '1'\n",
            "scripts/t_gitlab/transfer_review_rules.py": "def classify_response(): return 'ok'\n",
            "scripts/t_gitlab/transfer_review_matching.py": "def _norm(): return ''\n",
            "scripts/t_gitlab/transfer_review_evidence.py": (
                "from .models import VALUE\n"
                "from .transfer_review_input import load_review_input\n"
            ),
            "scripts/t_gitlab/transfer_review_exec.py": (
                "from .models import VALUE\n"
                "from .transfer_review import run_transfer_review\n"
                "from .transfer_review_evidence import verify_transfer_input\n"
            ),
            "scripts/t_gitlab/transfer_review_reconcile.py": (
                "from .transfer_review_evidence import verify_transfer_input\n"
                "from .transfer_review_input import load_review_input\n"
                "from .transfer_review_rules import classify_response\n"
            ),
            "scripts/t_gitlab/core_reconcile.py": (
                "from .models import VALUE\n"
                "def reconcile_mutation_readback(cmd):\n"
                "    if cmd == 'transfer-review':\n"
                "        from .transfer_review_reconcile import reconcile_transfer_review\n"
                "        return reconcile_transfer_review()\n"
            ),
            "scripts/t_gitlab/cli_exec.py": (
                "from .bridge_runner import execute_via_bridge\n"
                "from .core_reconcile import reconcile_mutation_readback\n"
                "from .models import VALUE\n"
                "def execute_local(command):\n"
                "    if command == 'transfer-review':\n"
                "        from .transfer_review_exec import execute_transfer_review\n"
                "        return execute_transfer_review()\n"
            ),
            "scripts/t_gitlab/auto_merge_cli.py": "def execute_auto_merge(): return 1\n",
            "scripts/t_gitlab/cli.py": (
                "from .cli_exec import execute_local\n"
                "from .models import VALUE\n"
                "from .validate import validate_command\n"
                "def main(command, params):\n"
                "    if command == 'transfer-review':\n"
                "        from .transfer_review_evidence import prepare_bridge_transfer_params\n"
                "        return prepare_bridge_transfer_params(params)\n"
                "    if command == 'auto-merge':\n"
                "        from .auto_merge_cli import execute_auto_merge\n"
                "        return execute_auto_merge()\n"
                "    return execute_local(command)\n"
            ),
            "scripts/t_gitlab/validate.py": (
                "from .models import VALUE\n"
                "def validate_command(command, params):\n"
                "    if command == 'transfer-review':\n"
                "        from .transfer_review_evidence import bind_transfer_input\n"
                "        from .transfer_review_input import validate_transfer_params\n"
                "        return validate_transfer_params(params)\n"
                "    return {}\n"
            ),
            "scripts/t_gitlab/bridge_stage.py": (
                "from .models import VALUE\n"
                "def build_lenovo_argv(command, params):\n"
                "    if params.get('input_file'):\n"
                "        from .transfer_review_evidence import stage_transfer_input_argv\n"
                "        return stage_transfer_input_argv(params)\n"
                "    return []\n"
            ),
            "scripts/t_gitlab/bridge_runner.py": (
                "from .bridge_stage import build_lenovo_argv\n"
                "from .models import VALUE\n"
                "def execute_via_bridge(command, params):\n"
                "    if command == 'transfer-review':\n"
                "        from .transfer_review_evidence import prepare_bridge_transfer_params\n"
                "        return prepare_bridge_transfer_params(params)\n"
                "    return build_lenovo_argv(command, params)\n"
            ),
            "scripts/t-gitlab.py": "from t_gitlab.cli import main\n",
            "scripts/t_git/__init__.py": "",
            "scripts/t_git/adapter.py": "ENTRY = 'scripts/t-gitlab.py'\n",
            "tests/t_gitlab/transfer_review_fakes.py": "from t_gitlab.cli import main\n",
            "tests/t_gitlab/transfer_review_test_support.py": (
                "from transfer_review_fakes import main\n"
                "ARGS = ['transfer-review', '--plan']\n"
            ),
            "tests/t_gitlab/test_transfer_review_apply.py": (
                "from transfer_review_fakes import main\n"
                "ARGS = ['transfer-review', '--apply']\n"
            ),
            "tests/t_gitlab/test_transfer_review_identity.py": (
                "from transfer_review_fakes import main\n"
                "ARGS = ['transfer-review', '--plan']\n"
            ),
            "tests/t_gitlab/test_transfer_review_helper.py": (
                '"""Transfer-review helper coverage."""\n'
                "from transfer_review_test_support import ARGS\n"
            ),
            "tests/t_gitlab/test_transfer_review_cli_string.py": (
                "from transfer_review_fakes import main\n"
                'COMMAND = "python scripts/t-gitlab.py transfer-review --plan"\n'
            ),
            "tests/t_gitlab/test_transfer_review_docs_only.py": (
                '"""transfer-review schema docs."""\n'
                "from transfer_review_fakes import main\n"
                "SCHEMA = 't-gitlab/transfer-review/1'\n"
                "INPUT_SCHEMA = 't-gitlab/transfer-review-input/1'\n"
                "HELP = 'See transfer-review for details'\n"
                "# transfer-review --plan in a comment\n"
            ),
            "tests/t_gitlab/test_transfer_review_direct_input.py": (
                "from t_gitlab.transfer_review_input import load_review_input\n"
            ),
            DIRECT_EVIDENCE_TEST: (
                "from t_gitlab.transfer_review_evidence import verify_transfer_input\n"
            ),
            AUTO_STORAGE_TEST: (
                "def test_mutate():\n"
                "    from t_gitlab.cli_exec import execute_local\n"
                "    assert execute_local('auto-merge') is None\n"
            ),
            AUTO_MERGE_TEST: "from t_gitlab.cli import main\n",
            "tests/t_gitlab/test_core_reconcile.py": (
                "from t_gitlab.core_reconcile import reconcile_mutation_readback\n"
            ),
            "tests/t_gitlab/test_validate.py": (
                "from t_gitlab.validate import validate_command\n"
            ),
            "tests/t_gitlab/test_bridge_staging.py": (
                "from t_gitlab.bridge_stage import build_lenovo_argv\n"
            ),
            "tests/t_gitlab/test_bridge_runner.py": (
                "from t_gitlab.bridge_runner import execute_via_bridge\n"
            ),
            "tests/t_gitlab/test_other.py": "from t_gitlab.other import OTHER\n",
            T_GIT_TEST: "from t_git.adapter import ENTRY\n",
        }.items():
            self.write(path, content)

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def selected(self, *paths: str) -> set[str]:
        plan = select_affected(self.root, list(paths))
        return {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }

    def test_transfer_review_modules_select_only_real_command_consumers(self):
        expected = {
            "scripts/t_gitlab/transfer_review.py": COMMAND_TESTS,
            "scripts/t_gitlab/transfer_review_rules.py": COMMAND_TESTS,
            "scripts/t_gitlab/transfer_review_matching.py": COMMAND_TESTS,
            "scripts/t_gitlab/transfer_review_exec.py": COMMAND_TESTS,
            "scripts/t_gitlab/transfer_review_reconcile.py": COMMAND_TESTS,
            "scripts/t_gitlab/transfer_review_evidence.py": COMMAND_TESTS | {DIRECT_EVIDENCE_TEST},
            "scripts/t_gitlab/transfer_review_input.py": COMMAND_TESTS | {DIRECT_INPUT_TEST, DIRECT_EVIDENCE_TEST},
            "scripts/t_gitlab/transfer_review_snapshot.py": COMMAND_TESTS | {DIRECT_INPUT_TEST, DIRECT_EVIDENCE_TEST},
        }
        for module, tests in expected.items():
            with self.subTest(module=module):
                selected = self.selected(module)
                self.assertEqual(selected, tests)
                self.assertTrue(
                    {AUTO_STORAGE_TEST, T_GIT_TEST, DOCS_ONLY_TEST}.isdisjoint(selected)
                )

    def test_direct_dispatcher_changes_keep_all_normal_consumers(self):
        direct_exec = self.selected("scripts/t_gitlab/cli_exec.py")
        self.assertTrue(
            {
                AUTO_STORAGE_TEST, T_GIT_TEST, DOCS_ONLY_TEST, AUTO_MERGE_TEST,
                *COMMAND_TESTS,
            } <= direct_exec
        )
        direct_cli = self.selected("scripts/t_gitlab/cli.py")
        self.assertTrue(
            {T_GIT_TEST, DOCS_ONLY_TEST, AUTO_MERGE_TEST, *COMMAND_TESTS} <= direct_cli
        )
        self.assertIn(
            "tests/t_gitlab/test_core_reconcile.py",
            self.selected("scripts/t_gitlab/core_reconcile.py"),
        )
        self.assertIn(
            "tests/t_gitlab/test_bridge_staging.py",
            self.selected("scripts/t_gitlab/bridge_stage.py"),
        )
        self.assertIn(
            "tests/t_gitlab/test_validate.py",
            self.selected("scripts/t_gitlab/validate.py"),
        )

    def test_unconditional_import_disables_command_guard(self):
        self.write(
            "scripts/t_gitlab/cli_exec.py",
            "from .bridge_runner import execute_via_bridge\n"
            "from .core_reconcile import reconcile_mutation_readback\n"
            "from .models import VALUE\n"
            "from .transfer_review_exec import execute_transfer_review\n"
            "def execute_local(command):\n"
            "    if command == 'transfer-review':\n"
            "        return execute_transfer_review()\n",
        )
        selected = self.selected("scripts/t_gitlab/transfer_review_exec.py")
        self.assertIn(AUTO_STORAGE_TEST, selected)
        self.assertTrue(COMMAND_TESTS <= selected)

    def test_shared_dependency_and_mixed_changes_stay_broad(self):
        shared = self.selected("scripts/t_gitlab/models.py")
        self.assertTrue(
            {
                "tests/t_gitlab/test_other.py", AUTO_STORAGE_TEST,
                T_GIT_TEST, DOCS_ONLY_TEST, "tests/t_gitlab/test_validate.py",
                "tests/t_gitlab/test_bridge_staging.py",
            } <= shared
        )
        mixed = self.selected("scripts/t_gitlab/transfer_review.py", "scripts/t_gitlab/cli_exec.py")
        self.assertTrue({AUTO_STORAGE_TEST, T_GIT_TEST, DOCS_ONLY_TEST} <= mixed)
        self.assertTrue(COMMAND_TESTS <= mixed)

    def test_unknown_guarded_dispatch_stays_unfiltered(self):
        self.assertEqual(
            self.selected("scripts/t_gitlab/auto_merge_cli.py"),
            {
                "tests/t_gitlab/test_auto_merge_cli.py",
                T_GIT_TEST, DOCS_ONLY_TEST, *COMMAND_TESTS,
            },
        )

    def test_deleted_command_module_still_selects_real_consumers(self):
        target = self.root / "scripts/t_gitlab/transfer_review_exec.py"
        target.unlink()
        selected = self.selected("scripts/t_gitlab/transfer_review_exec.py")
        self.assertEqual(selected, COMMAND_TESTS)
        self.assertTrue({AUTO_STORAGE_TEST, T_GIT_TEST, DOCS_ONLY_TEST}.isdisjoint(selected))


class RealRepoGitlabDispatchTests(unittest.TestCase):
    def test_transfer_review_plan_selects_exact_command_tests(self):
        plan = select_affected(ROOT, ["scripts/t_gitlab/transfer_review.py"])
        selected = {
            test for suite in plan["selected_suites"]
            for test in suite["test_files"]
        }
        self.assertEqual(
            selected,
            {
                "tests/t_gitlab/test_transfer_review_affirmative_regression.py",
                "tests/t_gitlab/test_transfer_review_apply.py",
                "tests/t_gitlab/test_transfer_review_bridge_retry.py",
                "tests/t_gitlab/test_transfer_review_identity.py",
                "tests/t_gitlab/test_transfer_review_input_digest_regression.py",
                "tests/t_gitlab/test_transfer_review_live.py",
                "tests/t_gitlab/test_transfer_review_plan.py",
                "tests/t_gitlab/test_transfer_review_post_id_preservation.py",
                "tests/t_gitlab/test_transfer_review_post_readback_regressions.py",
                "tests/t_gitlab/test_transfer_review_retry_actions.py",
                "tests/t_gitlab/test_transfer_review_retry_evidence.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
