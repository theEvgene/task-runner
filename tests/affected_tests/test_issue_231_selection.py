"""Selection contracts for #231 epic and shared queue-metrics/status surfaces."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import build_dependency_graph, select_affected  # noqa: E402


class Issue231SelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.write("scripts/lan_bridge/__init__.py", "")
        self.write("scripts/lan_bridge/queue_metrics.py", "def queue_metrics(root): return {}\n")
        self.write("scripts/t_lan/__init__.py", "")
        self.write(
            "scripts/t_lan/queue_metrics_view.py",
            "from pathlib import Path\n"
            "_QUEUE_METRICS_PATH = (\n"
            "    Path(__file__).resolve().parents[1] / 'lan_bridge' / 'queue_metrics.py'\n"
            ")\n"
            "def queue_metrics_fields(queue_root):\n"
            "    return {'queue_root': str(queue_root), 'path': str(_QUEUE_METRICS_PATH)}\n",
        )
        self.write(
            "scripts/t_lan/bridge_status.py",
            "from .queue_metrics_view import queue_metrics_fields\n"
            "def status(queue_root):\n"
            "    return queue_metrics_fields(queue_root)\n",
        )
        self.write(
            "scripts/t_lan/cli.py",
            "from .bridge_status import status\n"
            "def main(argv):\n"
            "    return status('queue') if argv and argv[0] == 'status' else {}\n",
        )
        self.write("scripts/t_gitlab/__init__.py", "")
        self.write(
            "scripts/t_gitlab/status_metrics.py",
            "from t_lan.queue_metrics_view import queue_metrics_fields\n",
        )
        self.write(
            "scripts/t_gitlab/cli.py",
            "from .status_metrics import queue_metrics_fields\n"
            "def main(argv):\n"
            "    return queue_metrics_fields('queue') if argv and argv[0] == 'status' else {}\n",
        )
        self.write("scripts/t_gitlab/status_helper.py", "VALUE = 1\n")
        self.write("tests/lan_bridge/__init__.py", "")
        self.write("tests/lan_bridge/test_queue_metrics.py", "import queue_metrics\n")
        self.write("tests/lan_bridge/test_metrics_history_budget.py", "import queue_metrics\n")
        self.write("tests/t_lan/__init__.py", "")
        self.write("tests/t_lan/helpers.py", "from t_lan.cli import main\n")
        self.write(
            "tests/t_lan/test_direct_status.py",
            "from tests.t_lan import helpers\n"
            "def run():\n"
            "    return helpers.call_cli(['status', '--target', 'primary'], env={})\n",
        )
        self.write(
            "tests/t_lan/test_loop_status.py",
            "from tests.t_lan import helpers\n"
            "def run():\n"
            "    for command in ('status', 'wait', 'recover'):\n"
            "        helpers.call_cli([command, '--target', 'primary'], env={})\n",
        )
        self.write(
            "tests/t_lan/test_subprocess_status.py",
            "import subprocess\n"
            "import sys\n"
            "from pathlib import Path\n"
            "from tests.t_lan import helpers\n"
            "SCRIPTS_DIR = Path(__file__).resolve().parents[2] / 'scripts'\n"
            "def run():\n"
            "    cmd = [sys.executable, '-X', 'utf8',\n"
            "           str(SCRIPTS_DIR / 't-lan.py'), 'status', '--json']\n"
            "    return subprocess.run(cmd, check=False)\n",
        )
        self.write(
            "tests/t_lan/test_other_route.py",
            "from tests.t_lan import helpers\n"
            "def run():\n"
            "    return helpers.call_cli(['worker-start', '--target', 'primary'], env={})\n",
        )
        self.write("tests/t_gitlab/__init__.py", "")
        self.write("tests/t_gitlab/helpers.py", "from t_gitlab.cli import main\n")
        self.write(
            "tests/t_gitlab/test_direct_status.py",
            "from tests.t_gitlab import helpers\n"
            "def run(f):\n"
            "    return f.cli('status', '--op-id', 'op-1')\n",
        )
        self.write(
            "tests/t_gitlab/test_concat_status.py",
            "from tests.t_gitlab import helpers\n"
            "COMMON = ['--op-id', 'op-1']\n"
            "def run():\n"
            "    return helpers.main(['status'] + COMMON)\n",
        )
        self.write(
            "tests/t_gitlab/test_subprocess_status.py",
            "import subprocess\n"
            "import sys\n"
            "from pathlib import Path\n"
            "from tests.t_gitlab import helpers\n"
            "ROOT = Path(__file__).resolve().parents[2]\n"
            "CLI = ROOT / 'scripts' / 't-gitlab.py'\n"
            "def run():\n"
            "    command = [sys.executable, '-X', 'utf8', str(CLI), 'status', '--json']\n"
            "    return subprocess.run(command, check=False)\n",
        )
        self.write(
            "tests/t_gitlab/test_shell_status.py",
            "from tests.t_gitlab import helpers\n"
            "COMMAND = 'python scripts/t-gitlab.py status --json'\n",
        )
        self.write(
            "tests/t_gitlab/test_auto_merge_status_only.py",
            "from tests.t_gitlab import helpers\n"
            "DATA = {'status': 'completed'}\n"
            "HINT = 't-gitlab auto-merge status'\n"
            "def run():\n"
            "    return helpers.main(['auto-merge', 'status'])\n",
        )
        self.write(
            "tests/t_gitlab/test_invalid_plan_data.py",
            "CASES = [('bad', ['status', '--host', 'gitlab.example'], 'error')]\n"
            "def run(f):\n"
            "    return f.cli('auto-merge', 'sync')\n",
        )
        self.write(
            "tests/t_gitlab/test_other_route.py",
            "from tests.t_gitlab import helpers\n"
            "def run():\n"
            "    return helpers.main(['merge-mr', '--url', 'https://example/1'])\n",
        )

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

    def test_queue_metrics_selects_direct_and_status_consumers_only(self):
        selected = self.selected("scripts/lan_bridge/queue_metrics.py")
        self.assertEqual(
            selected,
            {
                "tests/lan_bridge/test_queue_metrics.py",
                "tests/lan_bridge/test_metrics_history_budget.py",
                "tests/t_lan/test_direct_status.py",
                "tests/t_lan/test_loop_status.py",
                "tests/t_lan/test_subprocess_status.py",
                "tests/t_gitlab/test_direct_status.py",
                "tests/t_gitlab/test_concat_status.py",
                "tests/t_gitlab/test_subprocess_status.py",
                "tests/t_gitlab/test_shell_status.py",
            },
        )
        self.assertTrue({
            "tests/t_lan/test_other_route.py",
            "tests/t_gitlab/test_other_route.py",
            "tests/t_gitlab/test_auto_merge_status_only.py",
            "tests/t_gitlab/test_invalid_plan_data.py",
        }.isdisjoint(selected))

    def test_unconditional_import_disables_status_guard(self):
        self.write(
            "scripts/t_lan/queue_metrics_view.py",
            "import queue_metrics\n"
            "def queue_metrics_fields(queue_root):\n"
            "    return queue_metrics.queue_metrics(queue_root)\n",
        )
        selected = self.selected("scripts/lan_bridge/queue_metrics.py")
        self.assertTrue({
            "tests/lan_bridge/test_queue_metrics.py",
            "tests/lan_bridge/test_metrics_history_budget.py",
            "tests/t_lan/test_direct_status.py",
            "tests/t_gitlab/test_direct_status.py",
            "tests/t_lan/test_other_route.py",
            "tests/t_gitlab/test_other_route.py",
        } <= selected)

    def test_deleted_queue_metrics_still_selects_real_consumers(self):
        (self.root / "scripts/lan_bridge/queue_metrics.py").unlink()
        selected = self.selected("scripts/lan_bridge/queue_metrics.py")
        self.assertEqual(
            selected,
            {
                "tests/lan_bridge/test_queue_metrics.py",
                "tests/lan_bridge/test_metrics_history_budget.py",
                "tests/t_lan/test_direct_status.py",
                "tests/t_lan/test_loop_status.py",
                "tests/t_lan/test_subprocess_status.py",
                "tests/t_gitlab/test_direct_status.py",
                "tests/t_gitlab/test_concat_status.py",
                "tests/t_gitlab/test_subprocess_status.py",
                "tests/t_gitlab/test_shell_status.py",
            },
        )

    def test_mixed_changes_union_individual_selections(self):
        metrics = self.selected("scripts/lan_bridge/queue_metrics.py")
        helper = self.selected("scripts/t_gitlab/status_helper.py")
        mixed = self.selected(
            "scripts/lan_bridge/queue_metrics.py",
            "scripts/t_gitlab/status_helper.py",
        )
        self.assertEqual(mixed, metrics | helper)

    def test_epic_root_scripts_pair_only_with_focused_tests(self):
        self.write("scripts/epic_batch_lib/__init__.py", "")
        self.write("scripts/epic_batch_lib/cli.py", "def main(): return 0\n")
        self.write("scripts/epic_batch.py", "from epic_batch_lib.cli import main\n")
        self.write(
            "scripts/epic_read.py",
            '"""Submit python scripts/epic_batch.py --epic KEY to Lenovo."""\n'
            "WORKER_SCRIPT = 'scripts/epic_batch.py'\n"
            "def build_argv(epic):\n"
            "    return ['python', WORKER_SCRIPT, '--epic', epic]\n"
            "def add_help(parser):\n"
            "    parser.add_argument('--epic', help='passed to scripts/epic_batch.py')\n",
        )
        self.write("tests/epic_batch/test_epic_batch.py", "import unittest\n")
        self.write("tests/epic_batch/test_unrelated.py", "import unittest\n")
        self.write(
            "tests/epic_read/test_epic_read.py",
            "import epic_read\n"
            "EXPECTED = ['python', 'scripts/epic_batch.py', '--epic', 'LEL-42']\n",
        )
        self.write(
            "tests/epic_read/test_batch_contract.py",
            "import epic_read\n"
            "from epic_batch_lib.cli import main\n",
        )
        self.write("tests/epic_read/test_unrelated.py", "import unittest\n")

        forward, _, _, _ = build_dependency_graph(self.root)
        self.assertNotIn("scripts/epic_batch.py", forward["scripts/epic_read.py"])
        self.assertEqual(
            self.selected("scripts/epic_batch.py"),
            {"tests/epic_batch/test_epic_batch.py"},
        )
        self.assertEqual(
            self.selected("scripts/epic_read.py"),
            {
                "tests/epic_read/test_epic_read.py",
                "tests/epic_read/test_batch_contract.py",
            },
        )
        self.assertEqual(
            self.selected("scripts/epic_batch_lib/cli.py"),
            {
                "tests/epic_batch/test_epic_batch.py",
                "tests/epic_read/test_batch_contract.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
