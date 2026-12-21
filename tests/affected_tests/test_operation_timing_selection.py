"""Focused selector regressions for timing instrumentation and root Python tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "affected_tests.py"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], stderr=subprocess.STDOUT
    ).decode("utf-8")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=Selector Test", "-c", "user.email=selector@example.invalid",
         "commit", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _plan(root: Path, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), "--dry-run", "--json", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr + proc.stdout)
    return json.loads(proc.stdout)


class OperationTimingSelectionTests(unittest.TestCase):
    def _fixture_repo(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "scripts" / "t_lan").mkdir(parents=True)
        (root / "scripts" / "lan_bridge").mkdir(parents=True)
        (root / "tests" / "wide").mkdir(parents=True)
        (root / "tests" / "other").mkdir(parents=True)
        (root / "tests" / "lan_bridge").mkdir(parents=True)
        (root / "scripts" / "t_lan" / "__init__.py").write_text("", encoding="utf-8")
        (root / "scripts" / "operation_timings.py").write_text(
            "def record_from_log(*args, **kwargs):\n    return None\n", encoding="utf-8")
        (root / "scripts" / "t_lan" / "logging_jsonl.py").write_text(
            "def log_event():\n    return 'ok'\n", encoding="utf-8")
        (root / "scripts" / "lan_bridge" / "wait.py").write_text(
            "def stage_timings(payload):\n"
            "    started = payload.get('started_at')\n"
            "    finished = payload.get('finished_at')\n"
            "    if finished >= started:\n"
            "        return {'exec_s': finished - started, 'queue_s': 'unknown', "
            "'delivery_s': 'unknown'}\n"
            "    return {'exec_s': 'unknown', 'queue_s': 'unknown', 'delivery_s': 'unknown'}\n",
            encoding="utf-8")
        (root / "tests" / "lan_bridge" / "test_lan_bridge_recovery.py").write_text(
            "import unittest\nfrom lan_bridge.wait import stage_timings\n"
            "class T(unittest.TestCase):\n"
            "    def test_timings(self): self.assertEqual("
            "stage_timings({'started_at': 1, 'finished_at': 3.5})['exec_s'], 2.5)\n",
            encoding="utf-8")
        (root / "scripts" / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
        (root / "tests" / "test_operation_timings.py").write_text(
            "import unittest\nfrom t_lan.logging_jsonl import log_event\n"
            "class T(unittest.TestCase):\n    def test_x(self): pass\n", encoding="utf-8")
        (root / "tests" / "wide" / "test_wide.py").write_text(
            "import unittest\nfrom t_lan.logging_jsonl import log_event\n"
            "class T(unittest.TestCase):\n    def test_x(self): pass\n", encoding="utf-8")
        (root / "tests" / "other" / "test_other.py").write_text(
            "import unittest\nfrom other import VALUE\n"
            "class T(unittest.TestCase):\n    def test_x(self): pass\n", encoding="utf-8")
        _git(root, "init")
        return root

    def test_timing_only_hook_diff_narrows_but_unrelated_or_mixed_edit_does_not(self) -> None:
        root = self._fixture_repo()
        base = _commit(root, "base")
        hook = root / "scripts" / "t_lan" / "logging_jsonl.py"
        hook.write_text(
            "def log_event():\n    return 'ok'\n\n"
            "try:\n    from operation_timings import record_from_log\n"
            "    record_from_log('x', {})\nexcept Exception:\n    pass\n",
            encoding="utf-8",
        )
        timing = _commit(root, "timing hook")
        plan = _plan(root, "--base", base, "--head", timing)
        self.assertEqual([s["id"] for s in plan["selected_suites"]],
                         ["tests/test_operation_timings.py"])

        # Unrelated edit in another file still selects its own normal dependents.
        (root / "scripts" / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
        hook.write_text(
            hook.read_text(encoding="utf-8")
            + "\n# operation-timings: another passive hook\ntry:\n    from operation_timings import record_from_log\n"
              "    record_from_log('y', {})\nexcept Exception:\n    pass\n",
            encoding="utf-8",
        )
        mixed = _commit(root, "timing plus unrelated file")
        ids = {s["id"] for s in _plan(root, "--base", timing, "--head", mixed)["selected_suites"]}
        self.assertIn("tests/test_operation_timings.py", ids)
        self.assertIn("tests/other", ids)
        self.assertNotIn("tests/wide", ids)

        # An unrelated hunk in the same hook file must fall back to normal fanout.
        hook.write_text(hook.read_text(encoding="utf-8") + "\ndef unrelated():\n    return 7\n",
                        encoding="utf-8")
        bad = _commit(root, "mixed hook edit")
        ids = {s["id"] for s in _plan(root, "--base", mixed, "--head", bad)["selected_suites"]}
        self.assertIn("tests/wide", ids)

        # An unrelated edit in the same hunk as timing code must not qualify,
        # even if the timing block contains a generic token such as "resumed".
        hook.write_text(
            hook.read_text(encoding="utf-8")
            + "\n# operation-timings: passive hook\ntry:\n"
              "    from operation_timings import record_from_log\n"
              "    record_from_log('z', {})\nexcept Exception:\n    pass\n"
              "resumed = True\nUNRELATED = 7\n",
            encoding="utf-8",
        )
        same_hunk = _commit(root, "mixed single hunk")
        ids = {s["id"] for s in _plan(root, "--base", bad, "--head", same_hunk)["selected_suites"]}
        self.assertIn("tests/wide", ids)

        # A hunk that only has a generic token and no timing instrumentation
        # must not qualify either.
        (root / "scripts" / "t_lan" / "logging_jsonl.py").write_text(
            "def log_event():\n    return 'ok'\n\nresumed = True\n"
            "return_logging = resumed\n", encoding="utf-8")
        generic = _commit(root, "generic token only")
        ids = {s["id"] for s in _plan(root, "--base", same_hunk, "--head", generic)["selected_suites"]}
        self.assertIn("tests/wide", ids)

    def test_exec_s_arithmetic_change_keeps_consumer_tests_selected(self) -> None:
        root = self._fixture_repo()
        base = _commit(root, "base")
        wait = root / "scripts" / "lan_bridge" / "wait.py"
        wait.write_text(
            wait.read_text(encoding="utf-8").replace("finished - started", "finished + started"),
            encoding="utf-8",
        )
        changed = _commit(root, "change exec_s arithmetic")
        plan = _plan(root, "--base", base, "--head", changed)
        suites = {suite["id"]: suite for suite in plan["selected_suites"]}
        self.assertIn("tests/lan_bridge", suites)
        self.assertIn(
            "tests/lan_bridge/test_lan_bridge_recovery.py",
            suites["tests/lan_bridge"]["test_files"],
        )

    def test_root_python_test_executes_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_root_unit.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--root", str(root),
                 "--files", "tests/test_root_unit.py", "--json"],
                capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            out = json.loads(proc.stdout)
            result, = out["results"]
            self.assertTrue(result["passed"])
            self.assertEqual(result["id"], "tests/test_root_unit.py")
            self.assertIn("test_ok (", result["output_tail"])


if __name__ == "__main__":
    unittest.main()
