"""Entry-point contract tests: discovery, stable JSON, and plan wiring."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.cli import main


def call(argv, runner=None):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(argv, runner=runner)
    return code, json.loads(out.getvalue())


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_json_help_is_machine_readable_and_side_effect_free(self) -> None:
        code, payload = call(["--help", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["schema"], "t-git/1")
        self.assertEqual(payload["command_count"], 11)
        self.assertIn("log_file", payload)

    def test_command_help_reports_options(self) -> None:
        code, payload = call(["compare", "--help", "--json"])
        self.assertEqual(code, 0)
        names = {opt["name"] for opt in payload["command"]["options"]}
        self.assertIn("--github-pr", names)
        self.assertIn("--gitlab-mr", names)
        self.assertIn("--mapping-file", names)

    def test_pair_help_and_apply_contract(self) -> None:
        for command in ("sync-pair", "merge-pair"):
            with self.subTest(command=command):
                code, payload = call([command, "--help", "--json"])
                self.assertEqual(code, 0)
                names = {opt["name"] for opt in payload["command"]["options"]}
                self.assertTrue({"--config", "--op-id", "--state-dir", "--plan-sha256"} <= names)
                code, payload = call([command, "--config", str(self.root / "missing.json")])
                self.assertEqual(code, 2)
                self.assertFalse(payload["ok"])
                code, payload = call([command, "--config", str(self.root / "missing.json"),
                                      "--op-id", "pair-test", "--plan"])
                self.assertEqual(code, 2)
                self.assertEqual(payload["error"]["code"], "pair_file_unreadable")

    def test_unknown_command_is_structured(self) -> None:
        code, payload = call(["no-such-command"])
        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "unknown_command")

    def test_workflows_are_discoverable(self) -> None:
        code, payload = call(["workflows"])
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(payload["workflows"]), 4)

    def test_deps_plan_emits_planned_steps(self) -> None:
        worktree = self.root / "wt"
        worktree.mkdir()
        (worktree / "package.json").write_text("{}", encoding="utf-8")
        (worktree / "package-lock.json").write_text("{}", encoding="utf-8")
        cache = self.root / "cache"
        cache.mkdir()
        config = {
            "schema": "t-git-deps-config/1",
            "worktree": str(worktree), "cache_dir": str(cache),
            "scratch_root": str(self.root), "receipt": str(self.root / "r.json"),
            "lenovo": {"python": "C:/l/python.exe", "driver_dir": "C:/l/scripts",
                       "npm_cache": "C:/l/npm-cache", "shared": "//h/share",
                       "queue": "//h/share/q", "key_file": "C:/k"},
        }
        path = self.root / "deps.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        code, payload = call(["deps-restore", "--config", str(path), "--plan"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["planned"])
        self.assertIn("--lenovo-npm-cache", payload["steps"][0]["argv"])

    def test_eval_runs_offline_and_reports_metrics(self) -> None:
        code, payload = call(["eval"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["metrics"]["successRate"], 1.0)
        self.assertIsNotNone(payload["metrics"]["recovery"])


if __name__ == "__main__":
    unittest.main()
