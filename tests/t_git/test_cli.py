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
        self.assertEqual(payload["command_count"], 14)
        self.assertIn("log_file", payload)

    def test_command_help_reports_options(self) -> None:
        code, payload = call(["compare", "--help", "--json"])
        self.assertEqual(code, 0)
        names = {opt["name"] for opt in payload["command"]["options"]}
        self.assertIn("--github-pr", names)
        self.assertIn("--gitlab-mr", names)
        self.assertIn("--mapping-file", names)

    def test_sync_base_help_and_invalid_config_contract(self) -> None:
        code, payload = call(["sync-base", "--help", "--json"])
        self.assertEqual(code, 0)
        names = {opt["name"] for opt in payload["command"]["options"]}
        self.assertTrue({"--config", "--op-id", "--state-dir", "--plan-sha256", "--source-job-id"} <= names)
        def forbidden(argv):
            self.fail(f"invalid config must not execute a child: {argv}")
        code, payload = call(["sync-base", "--config", str(self.root / "missing.json"),
                              "--op-id", "base-test", "--source-job-id", "a" * 32,
                              "--state-dir", str(self.root / "state"), "--plan"], forbidden)
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "config-unreadable")
        self.assertFalse((self.root / "state").exists())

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

    def test_pair_invalid_config_branch_requires_input_without_dispatch(self) -> None:
        path = self.root / "pair.json"
        state = self.root / "state"
        log = self.root / "pair.log"
        common = {
            "schema": "t-git-pair/1",
            "github_pr": "https://github.example/owner/app/pull/11",
            "gitlab_mr": "https://gitlab.example/group/app/-/merge_requests/22",
            "mapping_file": str(self.root / "mapping.json"),
            "repo": str(self.root),
            "source_branch": "feature/a",
            "target_branch": "main",
            "bridge_config": str(self.root / "bridge.json"),
            "bridge_target": "fixture",
        }

        def forbidden_runner(argv):
            self.fail(f"Invalid config must not invoke a runner: {argv}")

        for command in ("sync-pair", "merge-pair"):
            config = dict(common)
            if command == "sync-pair":
                config.update(direction="github-to-gitlab", authorize=["sync-source"])
            else:
                config["authorize"] = ["restore-source"]
            for field in ("source_branch", "target_branch"):
                for branch in ("feature.", "feature.lock/topic"):
                    path.write_text(json.dumps({**config, field: branch}), encoding="utf-8")
                    for mode in (["--plan"], ["--plan-sha256", "a" * 64]):
                        with self.subTest(command=command, field=field, branch=branch, mode=mode):
                            code, payload = call([
                                command, "--config", str(path), "--op-id", "pair-bad-branch",
                                "--state-dir", str(state), "--log-file", str(log), *mode,
                            ], forbidden_runner)
                            self.assertEqual(code, 2, payload)
                            self.assertEqual(payload["exit_code"], 2)
                            self.assertFalse(payload["ok"])
                            self.assertEqual(payload["error"]["code"], "pair_config_invalid")
                            self.assertEqual(payload["error"]["details"],
                                             {"field": field, "reason": "invalid_branch"})
                            self.assertEqual(payload["input"]["reason_code"], "pair_config_invalid")
                            self.assertEqual([a["kind"] for a in payload["next_actions"]], ["input"])
                            self.assertFalse(state.exists())

    def test_mirror_pr_help_and_invalid_arguments_do_not_dispatch(self) -> None:
        code, payload = call(["mirror-pr", "--help", "--json"])
        self.assertEqual(code, 0)
        names = {opt["name"] for opt in payload["command"]["options"]}
        self.assertTrue({"--pr", "--config", "--op-id", "--state-dir",
                         "--draft", "--ready-if-clean", "--squash"} <= names)
        state = self.root / "mirror-state"

        def forbidden_runner(argv):
            self.fail(f"Invalid mirror-pr must not invoke a runner: {argv}")

        cases = [
            (["mirror-pr", "--config", str(self.root / "missing.json"),
              "--op-id", "mirror-bad", "--state-dir", str(state)],
             "mirror-pr-pr-required"),
            (["mirror-pr", "--pr", "29", "--op-id", "mirror-bad",
              "--state-dir", str(state)],
             "mirror-pr-config-required"),
            (["mirror-pr", "--pr", "29", "--config", str(self.root / "missing.json"),
              "--draft", "--ready-if-clean", "--op-id", "mirror-bad",
              "--state-dir", str(state)], "mirror-pr-mode-conflict"),
            (["mirror-pr", "--pr", "29", "--config", str(self.root / "missing.json"),
              "--op-id", "mirror-bad", "--state-dir", str(state)],
             "mirror-pr-config-invalid"),
        ]
        for argv, error_code in cases:
            with self.subTest(error_code=error_code, argv=argv):
                code, payload = call(argv, forbidden_runner)
                self.assertEqual(code, 2, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], error_code)
                self.assertFalse(state.exists())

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
