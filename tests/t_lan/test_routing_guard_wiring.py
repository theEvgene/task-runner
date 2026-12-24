"""Focused regression tests for t-lan CLI routing wiring and packing guard."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_lan.cli import main as t_lan_main  # noqa: E402
from t_lan.models import TLanError  # noqa: E402
from t_lan.packing import check_domain_boundaries, prepare_short_command  # noqa: E402


class RoutingGuardWiringTests(unittest.TestCase):
    def test_t_lan_help_json_lists_routing(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = t_lan_main(["--help", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        names = [cmd["name"] for cmd in payload["commands"]]
        self.assertIn("routing", names)

    def test_t_lan_routing_help_json_delegates(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = t_lan_main(["routing", "--help", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["prog"], "routing")

    def test_packing_guard_respects_exact_routing_exception(self) -> None:
        cmd_allowed = "glab mr view 1"
        cmd_other = "glab mr view 2"
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("T_ROUTING_STATE_DIR")
            os.environ["T_ROUTING_STATE_DIR"] = tmp
            try:
                with self.assertRaises(TLanError) as ctx:
                    check_domain_boundaries(cmd_allowed)
                self.assertEqual(ctx.exception.code, "boundary_gitlab_delegation")
                self.assertIn("t-lan routing disable", ctx.exception.hint or "")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = t_lan_main(
                        ["routing", "disable", "--service", "gitlab", "--command", cmd_allowed, "--user-authorized"]
                    )
                self.assertEqual(rc, 0)

                check_domain_boundaries(cmd_allowed)

                with self.assertRaises(TLanError) as ctx_other:
                    check_domain_boundaries(cmd_other)
                self.assertEqual(ctx_other.exception.code, "boundary_gitlab_delegation")

                with self.assertRaises(TLanError) as ctx_git:
                    check_domain_boundaries("git push origin main")
                self.assertEqual(ctx_git.exception.code, "boundary_git_delegation")

                buf_en = io.StringIO()
                with redirect_stdout(buf_en):
                    rc_en = t_lan_main(["routing", "enable", "--service", "gitlab", "--command", cmd_allowed])
                self.assertEqual(rc_en, 0)

                with self.assertRaises(TLanError) as ctx_after:
                    check_domain_boundaries(cmd_allowed)
                self.assertEqual(ctx_after.exception.code, "boundary_gitlab_delegation")
            finally:
                if old is None:
                    os.environ.pop("T_ROUTING_STATE_DIR", None)
                else:
                    os.environ["T_ROUTING_STATE_DIR"] = old

    def test_packing_guard_respects_jira_routing_exception(self) -> None:
        cmd_jira = "jira issue view PROJ-1"
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("T_ROUTING_STATE_DIR")
            os.environ["T_ROUTING_STATE_DIR"] = tmp
            try:
                with self.assertRaises(TLanError) as ctx:
                    check_domain_boundaries(cmd_jira)
                self.assertEqual(ctx.exception.code, "boundary_jira_delegation")
                self.assertIn("t-lan routing disable", ctx.exception.hint or "")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = t_lan_main(
                        ["routing", "disable", "--service", "jira", "--command", cmd_jira, "--user-authorized"]
                    )
                self.assertEqual(rc, 0)

                check_domain_boundaries(cmd_jira)
            finally:
                if old is None:
                    os.environ.pop("T_ROUTING_STATE_DIR", None)
                else:
                    os.environ["T_ROUTING_STATE_DIR"] = old

    def test_joined_permission_cannot_authorize_argv_shapes(self) -> None:
        cmd_joined = "glab search foo --closed"
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("T_ROUTING_STATE_DIR")
            os.environ["T_ROUTING_STATE_DIR"] = tmp
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = t_lan_main(
                        ["routing", "disable", "--service", "gitlab", "--command", cmd_joined, "--user-authorized"]
                    )
                self.assertEqual(rc, 0)

                for argv_shape in (
                    ["glab", "search", "foo --closed"],
                    ["glab", "search", "foo", "--closed"],
                ):
                    with self.assertRaises(TLanError) as ctx:
                        prepare_short_command(
                            command=None,
                            argv_json=json.dumps(argv_shape),
                            dialect="powershell",
                            timeout_seconds=30,
                            target="lenovo",
                        )
                    self.assertEqual(ctx.exception.code, "boundary_gitlab_delegation")
            finally:
                if old is None:
                    os.environ.pop("T_ROUTING_STATE_DIR", None)
                else:
                    os.environ["T_ROUTING_STATE_DIR"] = old

    def test_active_permission_accepts_string_refuses_encoded_command_argv(self) -> None:
        cmd_allowed = "glab mr view 99"
        encoded = base64.b64encode(cmd_allowed.encode("utf-16-le")).decode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("T_ROUTING_STATE_DIR")
            os.environ["T_ROUTING_STATE_DIR"] = tmp
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = t_lan_main(
                        ["routing", "disable", "--service", "gitlab", "--command", cmd_allowed, "--user-authorized"]
                    )
                self.assertEqual(rc, 0)

                prepared = prepare_short_command(
                    command=cmd_allowed,
                    argv_json=None,
                    dialect="powershell",
                    timeout_seconds=30,
                    target="lenovo",
                )
                self.assertIsNotNone(prepared)

                with self.assertRaises(TLanError) as ctx:
                    prepare_short_command(
                        command=None,
                        argv_json=json.dumps(["powershell", "-EncodedCommand", encoded]),
                        dialect="powershell",
                        timeout_seconds=30,
                        target="lenovo",
                    )
                self.assertEqual(ctx.exception.code, "boundary_gitlab_delegation")
            finally:
                if old is None:
                    os.environ.pop("T_ROUTING_STATE_DIR", None)
                else:
                    os.environ["T_ROUTING_STATE_DIR"] = old


if __name__ == "__main__":
    unittest.main()
