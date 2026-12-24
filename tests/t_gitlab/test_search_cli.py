"""Offline CLI, help, and error contracts for `t-gitlab search`."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK, TGitlabError  # noqa: E402
from t_gitlab.spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD  # noqa: E402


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


def _search_module(handler):
    module = types.ModuleType("t_gitlab.intent_search")
    module.search_commands = handler
    return module


class SearchCliContractTests(unittest.TestCase):
    def test_root_and_command_help_human_and_json_include_search(self) -> None:
        names = [spec["name"] for spec in COMMAND_SPECS]
        self.assertIn("search", names)
        self.assertEqual(MAX_COMMANDS_THRESHOLD, 33)
        self.assertLessEqual(len(COMMAND_SPECS), MAX_COMMANDS_THRESHOLD)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            boom = _search_module(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("help must not search")))
            with mock.patch.dict(sys.modules, {"t_gitlab.intent_search": boom}):
                code, help_json = _cli(["--help", "--json", *common])
                self.assertEqual(code, EXIT_OK)
                self.assertTrue(help_json["ok"])
                self.assertEqual(help_json["command_count"], len(COMMAND_SPECS))
                self.assertIn("search", [c["name"] for c in help_json["commands"]])
                search_spec = next(c for c in help_json["commands"] if c["name"] == "search")
                self.assertEqual(search_spec["kind"], "local")
                self.assertFalse(search_spec["supports_plan"])
                self.assertIn("routing", [c["name"] for c in help_json["commands"]])
                routing_spec = next(c for c in help_json["commands"] if c["name"] == "routing")
                self.assertEqual(routing_spec["kind"], "local")

                code_h, help_text = _cli_text(["--help", *common])
                self.assertEqual(code_h, EXIT_OK)
                self.assertIn("search", help_text)
                self.assertIn("Search CLI commands offline", help_text)

                code_cj, command_json = _cli(["search", "--help", "--json", *common])
                self.assertEqual(code_cj, EXIT_OK)
                self.assertTrue(command_json["ok"])
                command = command_json["command"]
                self.assertEqual(command["name"], "search")
                self.assertEqual(command["kind"], "local")
                self.assertFalse(command["supports_plan"])
                options = {option["name"]: option for option in command["options"]}
                self.assertEqual(set(options), {"--query", "--limit"})
                self.assertTrue(options["--query"]["required"])
                self.assertEqual(options["--query"]["type"], "string")
                self.assertEqual(options["--limit"]["type"], "integer")
                self.assertTrue(any("offline" in item for item in command["constraints"]))
                self.assertNotIn("--plan", [o["name"] for o in command_json["common_options"]])
                self.assertNotIn("--dry-run", [o["name"] for o in command_json["common_options"]])

                code_ch, command_text = _cli_text(["search", "--help", *common])
                self.assertEqual(code_ch, EXIT_OK)
                for token in ("--query", "--limit", "offline", "search"):
                    self.assertIn(token, command_text)

                code_rj, routing_json = _cli(["routing", "--help", "--json", *common])
                self.assertEqual(code_rj, EXIT_OK)
                self.assertEqual(routing_json["schema"], "routing-guard-cli/1")
                self.assertEqual(routing_json["prog"], "routing")
                self.assertEqual(routing_json["default_state"], "protected")
                self.assertEqual(set(routing_json["subcommands"]), {"disable", "enable", "status"})

    def test_search_runs_offline_without_auth_or_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            calls: list[tuple[str, int]] = []
            payload = {
                "schema": "t-gitlab/1",
                "ok": True,
                "command": "search",
                "results": [
                    {
                        "command": "overview",
                        "description": "Compact MR summary",
                        "help": "t-gitlab overview --help --json",
                    }
                ],
                "next_actions": [
                    {
                        "kind": "help",
                        "command": "t-gitlab overview --help --json",
                        "reason": "Inspect exact options",
                        "args": {"command": "overview"},
                    }
                ],
            }

            def search_commands(query: str, limit: int = 5) -> dict:
                calls.append((query, limit))
                return payload

            fake = _search_module(search_commands)
            with mock.patch.dict(sys.modules, {"t_gitlab.intent_search": fake}), \
                    mock.patch("t_gitlab.cli.GitLabClient", side_effect=AssertionError("search must not construct GitLabClient")), \
                    mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("search must not use bridge")), \
                    mock.patch("t_gitlab.cli.prepare_cli_route", side_effect=AssertionError("search must not prepare route")):
                code, out = _cli(["search", "--query", "show mr overview", *common])
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(out, payload)
                self.assertEqual(calls, [("show mr overview", 5)])

                code2, out2 = _cli(["search", "--query", "show mr overview", "--limit", "3", *common])
                self.assertEqual(code2, EXIT_OK, out2)
                self.assertEqual(out2, payload)
                self.assertEqual(calls[-1], ("show mr overview", 3))

            records = [
                json.loads(line)
                for line in (root / "log.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(any(r.get("command") == "search" and r.get("status") == "ok" for r in records))

    def test_search_validation_errors_are_clear_and_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            boom = _search_module(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("validation must not search")))
            with mock.patch.dict(sys.modules, {"t_gitlab.intent_search": boom}), \
                    mock.patch("t_gitlab.cli.GitLabClient", side_effect=AssertionError("search must not construct GitLabClient")):
                for argv, error_code in (
                    (["search"], "invalid_search_query"),
                    (["search", "--query", "   "], "invalid_search_query"),
                    (["search", "--query", "wait", "--limit", "0"], "invalid_search_limit"),
                    (["search", "--query", "wait", "--limit", "51"], "invalid_search_limit"),
                ):
                    with self.subTest(argv=argv):
                        code, out = _cli([*argv, *common])
                        self.assertEqual(code, EXIT_INVALID, out)
                        self.assertFalse(out["ok"])
                        self.assertEqual(out["error"]["code"], error_code)

                code_bad_int, out_bad_int = _cli(["search", "--query", "wait", "--limit", "abc", *common])
                self.assertEqual(code_bad_int, EXIT_INVALID)
                self.assertFalse(out_bad_int["ok"])
                self.assertEqual(out_bad_int["error"]["code"], "invalid_cli_args")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            with mock.patch.dict(sys.modules, {"t_gitlab.intent_search": None}):
                code, out = _cli(["search", "--query", "wait for pipeline", *common])
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"]["code"], "search_unavailable")

    def test_search_propagates_library_tgitlab_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "state"), "--log-file", str(root / "log.jsonl")]
            calls: list[tuple[str, int]] = []

            def failing(query: str, limit: int = 5) -> dict:
                calls.append((query, limit))
                raise TGitlabError(
                    "search_backend_failed",
                    "Search backend refused the query",
                    exit_code=1,
                    hint="Retry with a shorter query",
                )

            fake = _search_module(failing)
            with mock.patch.dict(sys.modules, {"t_gitlab.intent_search": fake}):
                code, out = _cli(["search", "--query", "broken", "--limit", "2", *common])
            self.assertEqual(code, 1, out)
            self.assertFalse(out["ok"])
            self.assertEqual(out["command"], "search")
            self.assertEqual(out["error"]["code"], "search_backend_failed")
            self.assertEqual(out["error"]["message"], "Search backend refused the query")
            self.assertEqual(out["error"]["hint"], "Retry with a shorter query")
            self.assertEqual(calls, [("broken", 2)])


if __name__ == "__main__":
    unittest.main()
