"""Selection contracts for command-scoped t-gitlab guards and docs targets."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402


class CommandScopedSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path, content in {
            "scripts/t_gitlab/__init__.py": "",
            "scripts/t_gitlab/devplatform.py": "def read_approvals():\n    return {}\n",
            "scripts/t_gitlab/core_approval.py": (
                "from .devplatform import read_approvals\n"
                "def approve_mr():\n    return read_approvals()\n"
                "def reconcile_approval():\n    return read_approvals()\n"
            ),
            "scripts/t_gitlab/core_write.py": (
                "from .core_approval import approve_mr\n"
                "def comment_line():\n    return None\n"
            ),
            "scripts/t_gitlab/core_reconcile.py": (
                "from .core_approval import reconcile_approval\n"
                "def reconcile_mutation_readback():\n    return reconcile_approval()\n"
            ),
            "scripts/t_gitlab/cli_resume.py": (
                "from .core_write import approve_mr\n"
                "from .core_reconcile import reconcile_mutation_readback\n"
                "def execute_resume():\n    return reconcile_mutation_readback()\n"
            ),
            "scripts/t_gitlab/auto_provider_reads.py": (
                "from .devplatform import read_approvals\n"
                "def read():\n    return read_approvals()\n"
            ),
            "scripts/t_gitlab/auto_provider.py": "from . import auto_provider_reads as reads\n",
            "scripts/t_gitlab/auto_runtime.py": "from .auto_provider import reads\n",
            "scripts/t_gitlab/auto_merge_cli.py": (
                "from . import auto_runtime\n"
                "def execute_auto_merge():\n    return auto_runtime\n"
            ),
            "scripts/t_gitlab/evals.py": "def run_evals():\n    return 1\n",
            "scripts/t_gitlab/cli_exec.py": (
                "from .auto_merge_cli import execute_auto_merge\n"
                "from .cli_resume import execute_resume\n"
                "from .core_reconcile import reconcile_mutation_readback\n"
                "from .core_write import approve_mr, comment_line\n"
                "def execute_local():\n    return execute_auto_merge()\n"
            ),
            "scripts/t_gitlab/cli.py": (
                "from .cli_exec import execute_local\n"
                "from .evals import run_evals\n"
                "def main(argv):\n"
                "    if argv[0] == 'eval':\n"
                "        return run_evals()\n"
                "    return execute_local()\n"
            ),
            "skills/t-gitlab/SKILL.md": "# skill\n",
            "docs/t-gitlab.md": "# docs\n",
            "tests/t_gitlab/test_dp_write.py": (
                "from t_gitlab import devplatform as dp\n"
                "from t_gitlab.core_approval import approve_mr, reconcile_approval\n"
            ),
            "tests/t_gitlab/test_approval_flow.py": (
                "from t_gitlab.core_approval import approve_mr\n"
            ),
            "tests/t_gitlab/test_cli_eval.py": (
                "from t_gitlab.cli import main\n"
                "def test_eval():\n    main(['eval'])\n"
            ),
            "tests/t_gitlab/test_cli_overview.py": (
                "from t_gitlab.cli import main\n"
                "def test_overview():\n    main(['overview'])\n"
            ),
            "tests/t_gitlab/test_cli_approve.py": (
                "from t_gitlab.cli import main\n"
                "def test_approve():\n    main(['approve'])\n"
            ),
            "tests/t_gitlab/test_data_approve.py": (
                "from t_gitlab.cli import main\n"
                "BODY = 'approve'\n"
                "def test_status():\n    main(['status'])\n"
            ),
            "tests/t_gitlab/test_auto_provider.py": (
                "from t_gitlab.auto_provider import reads\n"
            ),
            "tests/t_gitlab/test_cli_reply.py": (
                "from t_gitlab.cli import main\n"
                "def test_reply():\n    main(['reply'])\n"
            ),
            "tests/t_gitlab/test_cli_resume.py": (
                "from t_gitlab.cli import main\n"
                "def test_resume():\n    main(['resume'])\n"
            ),
            "tests/t_gitlab/test_cli_resume_approve.py": (
                "from t_gitlab.cli import main\n"
                "RECORD = {'command': 'approve'}\n"
                "def test_resume_approve():\n    main(['resume'])\n"
            ),
            "tests/t_gitlab/test_skill_docs.py": (
                "from pathlib import Path\n"
                "DOC = Path('skills/t-gitlab/SKILL.md').read_text(encoding='utf-8')\n"
            ),
            "tests/t_gitlab/test_doc_consumer.py": (
                "from pathlib import Path\n"
                "DOC = Path('docs/t-gitlab.md').read_text(encoding='utf-8')\n"
            ),
            "tests/t_gitlab/test_unrelated.py": "VALUE = 1\n",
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

    def test_dp_write_is_selected_for_approval_and_devplatform_edits(self):
        for changed in (
            "scripts/t_gitlab/core_approval.py",
            "scripts/t_gitlab/devplatform.py",
        ):
            with self.subTest(changed=changed):
                self.assertIn("tests/t_gitlab/test_dp_write.py", self.selected(changed))

    def test_approval_guard_keeps_approve_consumers_and_drops_data_only_tests(self):
        selected = self.selected("scripts/t_gitlab/core_approval.py")
        self.assertIn("tests/t_gitlab/test_approval_flow.py", selected)
        self.assertIn("tests/t_gitlab/test_dp_write.py", selected)
        self.assertIn("tests/t_gitlab/test_cli_approve.py", selected)
        self.assertNotIn("tests/t_gitlab/test_data_approve.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_reply.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_overview.py", selected)

    def test_devplatform_keeps_direct_and_auto_consumers_without_cli_leak(self):
        selected = self.selected("scripts/t_gitlab/devplatform.py")
        self.assertIn("tests/t_gitlab/test_dp_write.py", selected)
        self.assertIn("tests/t_gitlab/test_approval_flow.py", selected)
        self.assertIn("tests/t_gitlab/test_auto_provider.py", selected)
        self.assertIn("tests/t_gitlab/test_cli_approve.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_eval.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_overview.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_reply.py", selected)
        self.assertNotIn("tests/t_gitlab/test_data_approve.py", selected)

    def test_eval_guard_selects_only_eval_cli_consumers(self):
        selected = self.selected("scripts/t_gitlab/evals.py")
        self.assertIn("tests/t_gitlab/test_cli_eval.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_overview.py", selected)
        self.assertNotIn("tests/t_gitlab/test_cli_reply.py", selected)

    def test_recovery_guards_keep_resume_and_mutating_reconcile_consumers(self):
        resume = self.selected("scripts/t_gitlab/cli_resume.py")
        self.assertIn("tests/t_gitlab/test_cli_resume.py", resume)
        self.assertIn("tests/t_gitlab/test_cli_resume_approve.py", resume)
        self.assertNotIn("tests/t_gitlab/test_cli_overview.py", resume)

        reconcile = self.selected("scripts/t_gitlab/core_reconcile.py")
        self.assertIn("tests/t_gitlab/test_cli_approve.py", reconcile)
        self.assertIn("tests/t_gitlab/test_cli_resume_approve.py", reconcile)
        self.assertNotIn("tests/t_gitlab/test_cli_resume.py", reconcile)
        self.assertNotIn("tests/t_gitlab/test_cli_overview.py", reconcile)

    def test_skill_and_docs_targets_keep_only_consuming_tests(self):
        skill = self.selected("skills/t-gitlab/SKILL.md")
        self.assertIn("tests/t_gitlab/test_skill_docs.py", skill)
        self.assertNotIn("tests/t_gitlab/test_doc_consumer.py", skill)

        docs = self.selected("docs/t-gitlab.md")
        self.assertIn("tests/t_gitlab/test_doc_consumer.py", docs)
        self.assertNotIn("tests/t_gitlab/test_skill_docs.py", docs)


if __name__ == "__main__":
    unittest.main()
