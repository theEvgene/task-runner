"""Managed cmd binding keeps UNC argv intact, without running a remote shell."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "dell_lan"
sys.path.insert(0, str(SCRIPTS))

from dell_managed_binding import DRIVERS, bind_command, driver_argv, extra_argv
from dell_lan_common import Stop
from shell_command import build_for_transport

DIGEST = "a" * 64
UNC_REQUEST = r"\\fixture-server\LAN share\request.json"


class ManagedBindingTests(unittest.TestCase):
    def parts(self, driver, request=UNC_REQUEST):
        return [str(SCRIPTS / "python.exe"), str(SCRIPTS / driver),
                "--request", str(request), "--request-sha256", DIGEST]

    def test_cmd_unc_request_round_trip_for_each_managed_route(self):
        # Only the interpreter and driver are native fixture paths: the UNC
        # request is compared as argv, never opened on this host.
        for schema, driver in DRIVERS.items():
            with self.subTest(schema=schema):
                parts = self.parts(driver)
                command = build_for_transport(parts, "cmd")
                self.assertEqual(driver_argv(command, "cmd"),
                                 [parts[0], parts[1], UNC_REQUEST, DIGEST])
                reconcile = build_for_transport(parts + ["--reconcile"], "cmd")
                self.assertEqual(driver_argv(reconcile, "cmd"),
                                 [parts[0], parts[1], UNC_REQUEST, DIGEST])
                self.assertEqual(extra_argv(reconcile, "cmd"), ["--reconcile"])

    def test_cmd_legacy_unc_flow_tail_is_observable(self):
        # Historical signed jobs retain their documented same-id recovery.
        tail = ["--flow-dir", r"\\fixture-server\Tools share\legacy"]
        parts = self.parts("lenovo_publish.py")
        command = build_for_transport(parts + tail, "cmd")
        self.assertEqual(extra_argv(command, "cmd"), tail)

    def test_powershell_unc_request_unchanged(self):
        for schema, driver in DRIVERS.items():
            with self.subTest(schema=schema):
                parts = self.parts(driver)
                command = build_for_transport(parts + ["--reconcile"], "powershell")
                self.assertEqual(driver_argv(command, "powershell"),
                                 [parts[0], parts[1], UNC_REQUEST, DIGEST])
                self.assertEqual(extra_argv(command, "powershell"), ["--reconcile"])

    @unittest.skipUnless(os.name == "nt", "native Windows path binding")
    def test_windows_unc_paths_bind_exact_request_for_each_route(self):
        # Windows pathlib/ntpath lexical checks only; no SMB access or cmd.
        for schema, driver in DRIVERS.items():
            for dialect in ("cmd", "powershell"):
                with self.subTest(schema=schema, dialect=dialect):
                    parts = [r"C:\Program Files\Python\python.exe",
                             r"\\fixture-server\Tools share" + "\\" + driver,
                             "--request", UNC_REQUEST, "--request-sha256", DIGEST]
                    command = build_for_transport(parts, dialect)
                    bind_command(command, Path(UNC_REQUEST), DIGEST, schema, dialect)
                    with self.assertRaises(Stop) as caught:
                        bind_command(command, Path(UNC_REQUEST).with_name("other.json"),
                                     DIGEST, schema, dialect)
                    self.assertEqual(caught.exception.reason, "command-unbound")

    def test_native_paths_and_fail_closed_binding(self):
        request = SCRIPTS / "request with spaces.json"
        for schema, driver in DRIVERS.items():
            for dialect in ("cmd", "powershell"):
                with self.subTest(schema=schema, dialect=dialect):
                    parts = self.parts(driver, request)
                    command = build_for_transport(parts, dialect)
                    bind_command(command, request, DIGEST, schema, dialect)
                    for wrong_request, wrong_digest in (
                            (request.with_name("other.json"), DIGEST),
                            (request, "b" * 64)):
                        with self.assertRaises(Stop) as caught:
                            bind_command(command, wrong_request, wrong_digest,
                                         schema, dialect)
                        self.assertEqual(caught.exception.reason, "command-unbound")
        schema = next(iter(DRIVERS))
        parts = self.parts(DRIVERS[schema], request)
        command = build_for_transport(parts, "cmd")
        for malformed in (command + ' & echo nope', command + ' "extra"',
                          command[:-1], command + ' "!EXPAND!"'):
            with self.subTest(malformed=malformed), self.assertRaises(Stop) as caught:
                bind_command(malformed, request, DIGEST, schema, "cmd")
            self.assertEqual(caught.exception.reason, "command-unbound")


if __name__ == "__main__":
    unittest.main()
