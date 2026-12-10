"""Offline regressions: option-like filters, stop receipts and setup refusals."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "readiness"))
import selected_playwright as pw


class DescriptorFilterTests(unittest.TestCase):
    """Option-like filters are refused before any argv exists."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.raw = {"schema": pw.SCHEMA, "worktree": str(self.worktree),
                    "config": str(self.worktree / "playwright.config.ts"),
                    "filter": ["tests/a.spec.ts"], "revision": "a" * 40,
                    "runDir": str(self.root / "run"), "browsers": ["chromium"]}

    def test_leading_dash_filters_are_refused(self):
        for filters in (["-g"], ["--"], ["--config=other"], ["tests/a.spec.ts", "--project=x"]):
            self.raw["filter"] = filters
            with self.assertRaisesRegex(pw.NotStarted, "filter-invalid"):
                pw.descriptor(self.raw)

    def test_valid_filter_is_a_direct_positional_without_separator(self):
        argv = pw.test_argv("node", "cli", pw.descriptor(self.raw), self.root / "run")
        self.assertNotIn("--", argv)
        self.assertEqual(argv[argv.index("--output") + 2:], ["tests/a.spec.ts"])


class StopReceiptTests(unittest.TestCase):
    """Faults at the owned child boundary, independent of Node and Windows."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.run_dir = self.root / "run"
        self.revision = "a" * 40
        self.raw = {"schema": pw.SCHEMA, "worktree": str(self.worktree),
                    "config": str(self.worktree / "playwright.config.ts"),
                    "filter": ["test.spec.ts"], "revision": self.revision,
                    "runDir": str(self.run_dir), "browsers": ["chromium"],
                    "timeoutSeconds": 1}
        self.argv = [sys.executable, "fixture-cli", "test"]

    def run_child(self, waits, *, kill_error=None, observed=None):
        child = Mock(pid=12345)
        child.kill.side_effect = kill_error
        outcomes = iter(waits)
        receipt_path = self.run_dir / "receipt.json"

        def wait(*, timeout):
            running = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(running["state"], "running")
            self.assertIs(running["terminationConfirmed"], False)
            result = next(outcomes)
            if isinstance(result, BaseException):
                raise result
            return result

        child.wait.side_effect = wait
        git_head = Mock(return_value=observed or self.revision)

        def prepare(config, env, profile, preflight):
            # Even a complete-looking report cannot prove a still-live child exited.
            (self.run_dir / "report.json").write_text(json.dumps({"stats": {
                "expected": 1, "unexpected": 0, "flaky": 0, "skipped": 0}}), encoding="utf-8")
            return self.argv, env, str(self.root / "cache"), "1.50.0", self.revision

        with patch.object(pw, "prepare", side_effect=prepare), \
                patch.object(pw.subprocess, "Popen", return_value=child):
            receipt, code = pw.run_playwright(self.raw, preflight=Mock(), git_head=git_head)
        self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8")), receipt)
        self.assertTrue(Path(receipt["logPath"]).is_file())
        self.assertEqual(receipt["command"], self.argv)
        self.assertEqual(receipt["childPid"], child.pid)
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_args_list, [call(timeout=1), call(timeout=10)])
        if receipt["terminationConfirmed"]:
            git_head.assert_called_once_with("git", str(self.worktree.resolve()))
            self.assertEqual(list(self.run_dir.glob("localappdata-*")), [])
        else:
            git_head.assert_not_called()
            self.assertEqual(len(list(self.run_dir.glob("localappdata-*"))), 1)
            self.assertIsNone(receipt["counts"])
            self.assertIsNone(receipt["revision"]["observed"])
        return receipt, code

    def timeout(self, seconds):
        return subprocess.TimeoutExpired(self.argv, seconds)

    def test_second_wait_timeout_persists_unknown_instead_of_running(self):
        receipt, code = self.run_child([self.timeout(1), self.timeout(10)])
        self.assertEqual((receipt["state"], receipt["reason"], code),
                         ("unknown", "timeout-stop-unconfirmed", 3))
        self.assertIs(receipt["terminationConfirmed"], False)
        self.assertIsNone(receipt["exitCode"])
        self.assertEqual(receipt["stop"], {"kill": "requested", "wait": "timeout"})

    def test_timeout_and_confirmed_stop_preserve_real_exit_and_reason(self):
        receipt, code = self.run_child([self.timeout(1), -9], observed="b" * 40)
        self.assertEqual((receipt["state"], receipt["reason"], code), ("failed", "timeout", 1))
        self.assertIs(receipt["terminationConfirmed"], True)
        self.assertEqual(receipt["exitCode"], -9)
        self.assertEqual(receipt["stop"], {"kill": "requested", "wait": "confirmed"})
        self.assertEqual(receipt["revision"]["observed"], "b" * 40)

    def test_kill_failure_and_wait_failure_persist_unknown(self):
        receipt, code = self.run_child([self.timeout(1), OSError("private wait detail")],
                                       kill_error=PermissionError("private kill detail"))
        self.assertEqual((receipt["state"], receipt["reason"], code),
                         ("unknown", "timeout-stop-unconfirmed", 3))
        self.assertIs(receipt["terminationConfirmed"], False)
        self.assertIsNone(receipt["exitCode"])
        self.assertEqual(receipt["stop"], {"kill": "failed", "killError": "PermissionError",
                                           "wait": "failed", "waitError": "OSError"})
        self.assertNotIn("private", json.dumps(receipt))

    def test_kill_failure_but_exit_observed_is_failed_not_passed(self):
        receipt, code = self.run_child([self.timeout(1), 0], kill_error=ProcessLookupError())
        self.assertEqual((receipt["state"], receipt["reason"], code), ("failed", "timeout", 1))
        self.assertIs(receipt["terminationConfirmed"], True)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["stop"], {"kill": "failed", "killError": "ProcessLookupError",
                                           "wait": "confirmed"})

    def test_interruption_with_unconfirmed_stop_is_unknown(self):
        receipt, code = self.run_child([KeyboardInterrupt(), self.timeout(10)])
        self.assertEqual((receipt["state"], receipt["reason"], code),
                         ("unknown", "interrupted-stop-unconfirmed", 3))
        self.assertIs(receipt["terminationConfirmed"], False)

    def test_confirmed_interruption_preserves_exit_and_returns_130(self):
        receipt, code = self.run_child([KeyboardInterrupt(), 1])
        self.assertEqual((receipt["state"], receipt["reason"], receipt["exitCode"], code),
                         ("failed", "interrupted", 1, 130))
        self.assertIs(receipt["terminationConfirmed"], True)


class SetupReceiptTests(unittest.TestCase):
    """The actual selected CLI must distinguish pre-spawn and post-spawn I/O."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.run_dir = self.root / "run"
        self.descriptor = self.root / "descriptor.json"
        self.raw = {"schema": pw.SCHEMA, "worktree": str(self.worktree),
                    "config": str(self.worktree / "playwright.config.ts"),
                    "filter": ["test.spec.ts"], "revision": "a" * 40,
                    "runDir": str(self.run_dir), "browsers": ["chromium"]}

    def invoke(self):
        import contextlib
        import io
        import selected

        # Write the descriptor before fault injection at the selected runner's
        # filesystem boundary; invoke the same CLI main used in production.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = selected.main(["--playwright", str(self.descriptor)])
        return json.loads(out.getvalue()), code

    def write_descriptor(self):
        self.descriptor.write_text(json.dumps(self.raw), encoding="utf-8")

    def assert_not_started(self, reason):
        with patch.object(pw, "prepare") as prepare, \
                patch.object(pw.subprocess, "Popen") as spawn:
            receipt, code = self.invoke()
        self.assertEqual((receipt["state"], code), ("not-started", 2))
        reasons = (reason,) if isinstance(reason, str) else reason
        self.assertIn(receipt["reason"], reasons)
        for field in ("command", "exitCode", "logPath", "receiptPath"):
            self.assertIsNone(receipt[field])
        prepare.assert_not_called()
        spawn.assert_not_called()

    def test_existing_run_directory_never_reuses_previous_receipt(self):
        self.run_dir.mkdir()
        stale = b'{"state":"passed","exitCode":0}\n'
        (self.run_dir / "receipt.json").write_bytes(stale)
        (self.run_dir / "playwright.log").write_bytes(b"previous log")
        before = {p.name: p.read_bytes() for p in self.run_dir.iterdir()}
        self.write_descriptor()
        self.assert_not_started("run-directory-exists")
        self.assertEqual({p.name: p.read_bytes() for p in self.run_dir.iterdir()}, before)

    def test_unavailable_directory_with_regular_file_parent(self):
        parent = self.root / "not-a-directory"
        parent.write_bytes(b"keep")
        self.raw["runDir"] = str(parent / "run")
        self.write_descriptor()
        # Windows and POSIX may reject a regular-file ancestor at different
        # filesystem boundaries. Neither is evidence that a child started.
        self.assert_not_started(("run-directory-unavailable", "descriptor-path-unavailable",
                                 "run-directory-exists"))
        self.assertEqual(parent.read_bytes(), b"keep")

    def test_permission_denied_creating_run_directory(self):
        self.write_descriptor()
        original = Path.mkdir

        def mkdir(path, *args, **kwargs):
            if path == self.run_dir:
                raise PermissionError("private directory detail")
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", mkdir):
            self.assert_not_started("run-directory-unavailable")
        self.assertFalse(self.run_dir.exists())

    def test_log_open_failure_is_not_started(self):
        self.write_descriptor()
        original = Path.open

        def open_path(path, *args, **kwargs):
            if path == self.run_dir / "playwright.log":
                raise PermissionError("private log detail")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", open_path):
            self.assert_not_started("run-log-unavailable")
        self.assertFalse((self.run_dir / "receipt.json").exists())

    def test_profile_creation_failure_is_not_started(self):
        self.write_descriptor()
        with patch.object(pw.tempfile, "mkdtemp", side_effect=PermissionError("private profile detail")):
            self.assert_not_started("run-profile-unavailable")
        self.assertFalse((self.run_dir / "receipt.json").exists())
        # The log must be closed, including on Windows.
        (self.run_dir / "playwright.log").unlink()

    def test_refused_preflight_receipt_io_failure_remains_not_started(self):
        self.write_descriptor()
        with patch.object(pw, "prepare", side_effect=pw.NotStarted("cli-missing")), \
                patch.object(pw, "write_receipt", side_effect=PermissionError("private receipt detail")), \
                patch.object(pw.subprocess, "Popen") as spawn:
            receipt, code = self.invoke()
        self.assertEqual((receipt["state"], receipt["reason"], code),
                         ("not-started", "run-preflight-io-unavailable", 2))
        self.assertIsNone(receipt["receiptPath"])
        spawn.assert_not_called()

    def test_post_spawn_receipt_io_failure_remains_unknown(self):
        self.write_descriptor()
        child = Mock(pid=12345)
        child.wait.return_value = -9
        prepared = ([sys.executable, "fixture-cli"], {}, "cache", "1.50.0", "a" * 40)
        with patch.object(pw, "prepare", return_value=prepared), \
                patch.object(pw.subprocess, "Popen", return_value=child) as spawn, \
                patch.object(pw, "write_receipt", side_effect=PermissionError("private receipt detail")):
            receipt, code = self.invoke()
        self.assertEqual((receipt["state"], receipt["reason"], code),
                         ("unknown", "run-or-receipt-io-unavailable", 3))
        self.assertIsNone(receipt["exitCode"])
        spawn.assert_called_once()
        child.kill.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
