"""Offline CLI, validation, discovery and signed-bridge contracts for auto-merge."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

if __package__:
    from .bridge_target_fixtures import TargetFixture, parser_double
else:
    from bridge_target_fixtures import TargetFixture, parser_double
from t_gitlab.bridge_stage import build_lenovo_argv  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN  # noqa: E402
from t_gitlab.spec import AUTO_MERGE_ACTIONS, render_json_help  # noqa: E402

MR_URL = "https://gitlab.example/group/project/-/merge_requests/7"


def _cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, json.loads(buf.getvalue().strip())


def _cli_text(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, buf.getvalue()


class AutoMergeCliContractTests(unittest.TestCase):
    def test_discovery_help_workflows_and_docs(self) -> None:
        self.assertEqual(
            AUTO_MERGE_ACTIONS,
            ("enable", "disable", "status", "list", "history", "exclude", "include", "sync", "unpause"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            code, help_json = _cli(["--help", "--json", *common])
            self.assertEqual(code, EXIT_OK)
            self.assertIn("auto-merge", [c["name"] for c in help_json["commands"]])
            machine = render_json_help("auto-merge")
            self.assertTrue(machine["ok"])
            self.assertTrue(machine["command"]["supports_plan"])
            self.assertTrue(any("positional action" in item for item in machine["command"]["constraints"]))
            options = {o["name"]: o for o in machine["command"]["options"]}
            self.assertEqual(set(options), {"--host", "--project", "--target-branch", "--observe-only", "--resolve-discussions", "--url", "--limit"})

            code_h, help_text = _cli_text(["auto-merge", "--help", *common])
            self.assertEqual(code_h, EXIT_OK)
            self.assertIn("positional action", help_text)
            self.assertIn("enable", help_text)

            code_w, workflows = _cli(["workflows", *common])
            self.assertEqual(code_w, EXIT_OK)
            self.assertTrue(any("auto-merge" in str(step) for w in workflows["workflows"] for step in w["steps"]))

        skill = (REPO_ROOT / "skills" / "t-gitlab" / "SKILL.md").read_text(encoding="utf-8")
        doc = (REPO_ROOT / "docs" / "t-gitlab.md").read_text(encoding="utf-8")
        for text in (skill, doc):
            self.assertIn("auto-merge", text)
            self.assertIn("exclude", text)
            self.assertIn("include", text)
        self.assertIn("control(action, params)", doc)

    def test_validation_and_replayable_next_actions_per_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]

            cases = [
                (["enable", "--host", "GitLab.Example", "--project", "group/proj", "--target-branch", "main", "--observe-only", "--resolve-discussions"],
                 {"action": "enable", "host": "gitlab.example", "project": "group/proj", "target_branch": "main", "observe_only": True, "resolve_discussions": True},
                 ["--host", "--project", "--target-branch", "--observe-only", "--resolve-discussions"]),
                (["enable", "--host", "gitlab.example", "--project", "group/proj"],
                 {"action": "enable", "host": "gitlab.example", "project": "group/proj", "observe_only": False, "resolve_discussions": False},
                 ["--host", "--project"]),
                (["disable"], {"action": "disable"}, []),
                (["status"], {"action": "status"}, []),
                (["list"], {"action": "list"}, []),
                (["history", "--limit", "20"], {"action": "history", "limit": 20}, ["--limit"]),
                (["exclude", "--url", MR_URL], {"action": "exclude", "url": MR_URL}, ["--url"]),
                (["include", "--url", MR_URL], {"action": "include", "url": MR_URL}, ["--url"]),
                (["unpause", "--url", MR_URL], {"action": "unpause", "url": MR_URL}, ["--url"]),
                (["sync"], {"action": "sync"}, []),
            ]
            for action_argv, expected, flags in cases:
                with self.subTest(action=action_argv[0]):
                    code, out = _cli(["validate", "--target-command", "auto-merge", *action_argv, *common])
                    self.assertEqual(code, EXIT_OK, out)
                    self.assertEqual(out["validated_params"], expected)
                    action, = out["next_actions"]
                    self.assertTrue(action["command"].startswith(f"t-gitlab auto-merge {action_argv[0]}"))
                    for flag in flags:
                        self.assertIn(flag, action["command"])
                        self.assertIn(flag.lstrip("-").replace("-", "_"), action["args"])

    def test_clear_validation_errors_without_queue_or_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            for argv, error_code in (
                (["auto-merge"], "invalid_auto_merge_action"),
                (["auto-merge", "bogus"], "invalid_auto_merge_action"),
                (["auto-merge", "enable", "--project", "group/proj"], "missing_host"),
                (["auto-merge", "enable", "--host", "gitlab.example"], "missing_project"),
                (["auto-merge", "enable", "--host", "bad host", "--project", "group/proj"], "invalid_host"),
                (["auto-merge", "enable", "--host", "gitlab.example", "--project", "bad"], "invalid_project"),
                (["auto-merge", "history", "--limit", "0"], "invalid_limit"),
                (["auto-merge", "history", "--limit", "501"], "invalid_limit"),
                (["auto-merge", "exclude"], "missing_url"),
                (["auto-merge", "include", "--url", "http://bad/x"], "invalid_mr_url"),
                (["auto-merge", "unpause"], "missing_url"),
                (["auto-merge", "unpause", "--url", "http://bad/x"], "invalid_mr_url"),
                (["auto-merge", "status", "--url", MR_URL], "unexpected_auto_merge_option"),
                (["auto-merge", "disable", "--observe-only"], "unexpected_auto_merge_option"),
                (["auto-merge", "sync", "--limit", "2"], "unexpected_auto_merge_option"),
            ):
                with self.subTest(argv=argv):
                    with mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("dispatch must not run")):
                        code, out = _cli([*argv, *common])
                    self.assertEqual(code, EXIT_INVALID, out)
                    self.assertFalse(out["ok"])
                    self.assertEqual(out["error"]["code"], error_code)

    def test_plan_is_offline_and_never_dispatches_or_loads_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            with mock.patch.dict(os.environ, {"USERPROFILE": str(fake_home), "HOME": str(fake_home)}, clear=False), \
                    mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("plan must not dispatch")), \
                    mock.patch("t_gitlab.cli.execute_local", side_effect=AssertionError("plan must not execute locally")):
                for flag in ("--plan", "--dry-run"):
                    code, out = _cli([
                        "auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                        "--target-branch", "main", "--observe-only", flag, *common,
                    ])
                    self.assertEqual(code, EXIT_OK, out)
                    self.assertTrue(out["planned"])
                    self.assertEqual(out["action"], "enable")
                    self.assertEqual(out["validated_params"]["observe_only"], True)
                    self.assertEqual(out["validated_params"]["resolve_discussions"], False)


class AutoMergeLocalAndBridgeTests(unittest.TestCase):
    def test_lenovo_local_calls_control_once_and_op_id_recovery_does_not_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls: list[tuple[str, dict]] = []

            def control(action: str, params: dict) -> tuple[dict, int]:
                calls.append((action, params))
                return {"ok": True, "action": action, "result": {"count": len(calls)}}, 0

            common = ["--mode", "lenovo-local", "--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            with mock.patch("t_gitlab.auto_runtime.control", new=control):
                argv = [
                    "auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                    "--target-branch", "main", "--observe-only", "--resolve-discussions",
                    "--op-id", "am-local-1", *common,
                ]
                code1, out1 = _cli(argv)
                self.assertEqual(code1, EXIT_OK, out1)
                self.assertEqual(calls, [("enable", {
                    "host": "gitlab.example", "project": "group/proj", "target_branch": "main",
                    "observe_only": True, "resolve_discussions": True,
                })])
                self.assertEqual(out1["command"], "auto-merge")
                self.assertEqual(out1["action"], "enable")
                self.assertEqual(out1["op_id"], "am-local-1")

                code2, out2 = _cli(argv)
                self.assertEqual(code2, EXIT_OK, out2)
                self.assertEqual(len(calls), 1, "same op-id must not invoke control twice")
                self.assertTrue(out2["reconciled"])

                code3, out3 = _cli([
                    "auto-merge", "disable", "--op-id", "am-local-1", *common,
                ])
                self.assertEqual(code3, EXIT_INVALID, out3)
                self.assertEqual(out3["error"]["code"], "op_id_request_mismatch")
                self.assertEqual(len(calls), 1)

                code4, out4 = _cli([
                    "auto-merge", "exclude", "--url", MR_URL, "--op-id", "am-local-2", *common,
                ])
                self.assertEqual(code4, EXIT_OK, out4)
                self.assertEqual(calls[-1], ("exclude", {"url": MR_URL}))

    def test_bridge_lenovo_argv_keeps_positional_action_and_options(self) -> None:
        cfg = {"lenovo_python": r"C:\Python\python.exe", "lenovo_checkout": r"C:\tools\task-runner"}
        enable, _ = build_lenovo_argv(
            "auto-merge",
            {
                "action": "enable", "host": "gitlab.example", "project": "group/proj",
                "target_branch": "main", "observe_only": True, "resolve_discussions": True,
                "op_id": "am-bridge-1",
            },
            cfg,
            "am-bridge-1",
        )
        self.assertEqual(enable[4:8], ["auto-merge", "enable", "--mode", "lenovo-local"])
        for flag in ("--host", "--project", "--target-branch", "--observe-only", "--resolve-discussions", "--op-id"):
            self.assertIn(flag, enable)
        self.assertNotIn("--action", enable)
        self.assertEqual(enable[enable.index("--host") + 1], "gitlab.example")

        history, _ = build_lenovo_argv("auto-merge", {"action": "history", "limit": 20}, cfg, "am-bridge-2")
        self.assertEqual(history[4:8], ["auto-merge", "history", "--mode", "lenovo-local"])
        self.assertEqual(history[history.index("--limit") + 1], "20")

        exclude, _ = build_lenovo_argv("auto-merge", {"action": "exclude", "url": MR_URL}, cfg, "am-bridge-3")
        self.assertEqual(exclude[4:8], ["auto-merge", "exclude", "--mode", "lenovo-local"])
        self.assertEqual(exclude[exclude.index("--url") + 1], MR_URL)

    def test_signed_bridge_route_roundtrip_and_no_duplicate_job_on_op_id_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = TargetFixture(Path(tmp))
            op_id = "am-bridge-op-1"
            base = [
                "auto-merge", "enable", "--host", "gitlab.example", "--project", "group/proj",
                "--target-branch", "main", "--observe-only", "--op-id", op_id,
            ]
            with parser_double():
                code1, out1 = fixture.cli(*base, *fixture.named_args("secondary"))
            self.assertEqual(code1, EXIT_UNKNOWN, out1)
            self.assertEqual(out1["error"]["code"], "bridge_fetch_timeout")
            jobs = fixture.job_files("secondary")
            self.assertEqual(len(jobs), 1)

            # Inspect the sealed job command argv: one signed request with positional action and options.
            record = fixture.store.get_operation(op_id)
            job_id = record["job_id"]
            self.assertEqual(record["command"], "auto-merge")
            self.assertEqual(record["params"]["action"], "enable")
            fixture.complete(op_id)

            # Same request and op-id re-fetches the original result instead of publishing another job.
            with parser_double():
                code2, out2 = fixture.cli(*base, *fixture.named_args("secondary"))
            self.assertEqual(code2, EXIT_OK, out2)
            self.assertTrue(out2["ok"])
            self.assertEqual(out2["job_id"], job_id)
            self.assertEqual(len(fixture.job_files("secondary")), 1)

            # Completed op-id replay also stays cached with no new queue publication.
            with parser_double():
                code3, out3 = fixture.cli(*base, *fixture.named_args("secondary"))
            self.assertEqual(code3, EXIT_OK, out3)
            self.assertTrue(out3.get("resumed"))
            self.assertEqual(len(fixture.job_files("secondary")), 1)

            # Reusing the op-id for another action is rejected before dispatch.
            with parser_double():
                code4, out4 = fixture.cli("auto-merge", "disable", "--op-id", op_id, *fixture.named_args("secondary"))
            self.assertEqual(code4, EXIT_INVALID, out4)
            self.assertEqual(out4["error"]["code"], "op_id_request_mismatch")
            self.assertEqual(len(fixture.job_files("secondary")), 1)


if __name__ == "__main__":
    unittest.main()
