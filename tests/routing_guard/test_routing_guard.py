from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import routing_guard  # noqa: E402


class TestRoutingGuard(unittest.TestCase):
    def test_default_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {"T_ROUTING_STATE_DIR": tmp_dir}
        ):
            self.assertFalse(routing_guard.is_disabled("gitlab", "glab mr view 1"))
            rc = routing_guard.main(
                ["status", "--service", "gitlab", "--command", "glab mr view 1"]
            )
            self.assertEqual(rc, 0)

    def test_disable_requires_user_authorized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {"T_ROUTING_STATE_DIR": tmp_dir}
        ):
            rc = routing_guard.main(
                ["disable", "--service", "jira", "--command", "jira issue view T-1"]
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(routing_guard.is_disabled("jira", "jira issue view T-1"))

    def test_minutes_bounded_positive_int(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {"T_ROUTING_STATE_DIR": tmp_dir}
        ):
            for bad in ("0", "-5", str(routing_guard.MAX_MINUTES + 1)):
                rc = routing_guard.main(
                    [
                        "disable",
                        "--service",
                        "gitlab",
                        "--command",
                        "glab mr view 1",
                        "--minutes",
                        bad,
                        "--user-authorized",
                    ]
                )
                self.assertNotEqual(rc, 0)
            self.assertFalse(routing_guard.is_disabled("gitlab", "glab mr view 1"))

    def test_expiry_and_exact_command_with_secret_free_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {"T_ROUTING_STATE_DIR": tmp_dir}
        ):
            now = 1_000_000.0
            with mock.patch.object(routing_guard.time, "time", side_effect=lambda: now):
                secret_cmd = "glab mr view --token glpat-secret-123"
                rc = routing_guard.main(
                    [
                        "disable",
                        "--service",
                        "gitlab",
                        "--command",
                        secret_cmd,
                        "--user-authorized",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(routing_guard.is_disabled("gitlab", secret_cmd))
                self.assertFalse(routing_guard.is_disabled("gitlab", "glab mr view 2"))
                self.assertFalse(routing_guard.is_disabled("jira", secret_cmd))

                # Advance past default 10 minutes
                now += 10 * 60 + 1
                self.assertFalse(routing_guard.is_disabled("gitlab", secret_cmd))

                rc = routing_guard.main(
                    ["enable", "--service", "gitlab", "--command", secret_cmd]
                )
                self.assertEqual(rc, 0)
                self.assertFalse(routing_guard.is_disabled("gitlab", secret_cmd))

            audit_text = (Path(tmp_dir) / routing_guard.AUDIT_FILENAME).read_text(
                encoding="utf-8"
            )
            self.assertNotIn("glpat-secret-123", audit_text)
            records = [json.loads(line) for line in audit_text.strip().splitlines()]
            self.assertEqual([r["action"] for r in records], ["disable", "enable"])
            self.assertEqual(records[0]["minutes"], routing_guard.DEFAULT_MINUTES)
            self.assertTrue(all("command_sha256" in r for r in records))

    def test_help_json(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = routing_guard.main(["--help", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["schema"], "routing-guard-cli/1")
        self.assertIn("disable", payload["subcommands"])
        self.assertIn("enable", payload["subcommands"])
        self.assertIn("status", payload["subcommands"])

    def test_failed_audit_never_grants_exception_and_enable_still_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch.dict(
            os.environ, {"T_ROUTING_STATE_DIR": tmp_dir}
        ):
            audit_dir = Path(tmp_dir) / routing_guard.AUDIT_FILENAME
            audit_dir.mkdir()
            secret_cmd = "glab mr view --token glpat-secret-999"

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = routing_guard.main(
                    [
                        "disable",
                        "--service",
                        "gitlab",
                        "--command",
                        secret_cmd,
                        "--user-authorized",
                    ]
                )
            self.assertNotEqual(rc, 0)
            err = json.loads(stderr.getvalue())
            self.assertEqual(err["error"], "audit_write_failed")
            self.assertNotIn("glpat-secret-999", json.dumps(err))
            self.assertFalse(routing_guard.is_disabled("gitlab", secret_cmd))

            # Even if state was disabled earlier, enable still restores when audit is a directory
            rc = routing_guard.main(
                ["enable", "--service", "gitlab", "--command", secret_cmd]
            )
            self.assertEqual(rc, 0)
            self.assertFalse(routing_guard.is_disabled("gitlab", secret_cmd))

    def test_loader_rejects_bad_expiry_and_preserves_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir, mock.patch(
            "scripts.routing_guard.time.time", return_value=1000.0
        ):
            state_path = Path(tmp_dir) / routing_guard.STATE_FILENAME
            state_path.write_text(
                '{"disabled": {'
                '"valid": 1600, '
                '"inf_val": 1e999, '
                '"over_limit": 90000, '
                '"overflow_int": ' + str(10**400) + ', '
                '"bool_val": true, '
                '"str_val": "1600"'
                "}}",
                encoding="utf-8",
            )
            loaded = routing_guard._load_disabled_map(state_path)
            self.assertEqual(loaded, {"valid": 1600.0})


if __name__ == "__main__":
    unittest.main()
