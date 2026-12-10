"""Offline Node/Playwright fixture; the Windows port check is a subprocess double."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "readiness"))
import selected_playwright as pw


def git_head(git, repo):
    return subprocess.check_output([git, "-C", repo, "rev-parse", "HEAD"], text=True).strip()


@unittest.skipUnless(shutil.which("node") and shutil.which("git"), "Node and Git required")
class PlaywrightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        # mise shims need the original LOCALAPPDATA to resolve their install.
        # Pin the actual Node before the fixture replaces the user's profile.
        node = shutil.which("node")
        self.assertIsNotNone(node)
        resolved = subprocess.run([node, "-p", "process.execPath"],
                                  cwd=self.worktree, capture_output=True,
                                  text=True, timeout=30, check=True)
        self.node = Path(resolved.stdout.strip()).resolve(strict=True)
        self.assertTrue(self.node.is_file())
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "base"], check=True)
        self.revision = git_head("git", str(self.worktree))
        self.profile = self.root / "profile"
        self.cache = self.profile / "ms-playwright"
        self.cache.mkdir(parents=True)
        (self.cache / "browser").write_text("fixture")
        self.modules = self.worktree / "node_modules"
        self.package("@playwright/test", {"version": "1.50.0", "bin": {"playwright": "cli.cjs"}})
        self.package("playwright", {"version": "1.50.0", "main": "index.cjs", "engines": {"node": ">=18"}})
        self.package("playwright-core", {"version": "1.50.0"})
        (self.modules / "playwright" / "index.cjs").write_text('''
const fs = require('fs'), path = require('path');
module.exports = {chromium: {
  executablePath: () => path.join(process.env.PLAYWRIGHT_BROWSERS_PATH, 'browser'),
  launch: async () => {
    if (!fs.existsSync(path.join(process.env.PLAYWRIGHT_BROWSERS_PATH,'browser'))) throw Error('missing');
    if (process.env.LOCALAPPDATA === process.env.FIXTURE_PROFILE) throw Error('not isolated');
    return {close: async () => {}};
  }
}};
''')
        # Mirror Playwright 1.61.1's own rule (playwright/lib/program.js):
        # positional arguments after '--' are not test filters, so a separator
        # placed before the filter silently selects the whole testDir.
        (self.modules / "@playwright/test/cli.cjs").write_text('''
const fs = require('fs'), path = require('path');
if (process.argv[2] === '--version') {console.log('Version 1.50.0'); process.exit(0);}
if (process.argv[2] !== 'test' || process.env.LOCALAPPDATA === process.env.FIXTURE_PROFILE) process.exit(99);
if (!fs.existsSync(path.join(process.env.PLAYWRIGHT_BROWSERS_PATH,'browser'))) process.exit(98);
const argv = process.argv.slice(3);
const dash = argv.indexOf('--');
const visible = dash < 0 ? argv : argv.slice(0, dash);
const valueOptions = new Set(['--config','-c','--output','--reporter','--workers','-j','--project','--grep','-g','--grep-invert','--timeout','--retries','--max-failures','--repeat-each','--shard']);
const filters = [];
for (let index = 0; index < visible.length; index += 1) {
  const item = visible[index];
  if (item.startsWith('-')) { if (valueOptions.has(item)) index += 1; continue; }
  filters.push(item);
}
// The fixture testDir holds tests/a.spec.ts and tests/b.spec.ts. Only an
// exact single-file filter selects one test; no filter selects both.
const selected = filters.length ? filters : ['tests/a.spec.ts', 'tests/b.spec.ts'];
const requested = selected.length === 1 && selected[0] === 'tests/a.spec.ts';
const stats = requested ? {expected:1,unexpected:0,flaky:0,skipped:0} : {expected:1,unexpected:1,flaky:0,skipped:0};
fs.writeFileSync(process.env.PLAYWRIGHT_JSON_OUTPUT_FILE, JSON.stringify({stats}));
console.log(JSON.stringify({filters, selected}));
process.exit(requested ? Number(process.env.FIXTURE_EXIT || 0) : 1);
''')
        specs = self.worktree / "tests"
        specs.mkdir()
        (specs / "a.spec.ts").write_text("// requested fixture spec")
        (specs / "b.spec.ts").write_text("// must not be selected")
        self.config = self.worktree / "playwright.config.ts"
        self.config.write_text("// fixture")
        self.raw = {"schema": pw.SCHEMA, "worktree": str(self.worktree), "config": str(self.config),
                    "filter": ["tests/a.spec.ts"], "revision": self.revision,
                    "runDir": str(self.root / "run"), "browsers": ["chromium"]}

    def package(self, name, metadata):
        folder = self.modules / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps(metadata), encoding="utf-8")

    def preflight(self, desc):
        observed = git_head("git", desc["check"]["cwd"])
        ok = observed == desc["check"]["expectedRevision"]
        return {"state": "confirmed" if ok else "refused", "reason": "confirmed" if ok else "revision-stale", "observed": observed}

    def run_fixture(self, *, exit_code=0, guard_error=None):
        env = {"LOCALAPPDATA": str(self.profile), "FIXTURE_PROFILE": str(self.profile), "FIXTURE_EXIT": str(exit_code)}
        # Keep real Node execution, but make the fixture's tool lookup independent
        # of any profile-sensitive shim. Other tools retain normal discovery.
        original_which = shutil.which

        def fixture_which(command, *args, **kwargs):
            if command == "node":
                return str(self.node)
            return original_which(command, *args, **kwargs)

        with patch.dict(os.environ, env), \
                patch.object(pw.shutil, "which", side_effect=fixture_which), \
                patch.object(pw, "guard", side_effect=guard_error) as guard:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            result, code = pw.run_playwright(self.raw, preflight=self.preflight, git_head=git_head)
        self.assertEqual(json.loads(Path(result["receiptPath"]).read_text()), result)
        self.assertTrue(Path(result["logPath"]).is_file())
        return result, code, guard.call_count

    def test_isolated_success(self):
        result, code, guards = self.run_fixture()
        self.assertEqual((result["state"], code, guards), ("passed", 0, 2))
        self.assertEqual(result["cachePath"], str(self.cache))
        self.assertEqual(Path(result["command"][0]).resolve(), self.node)
        self.assertEqual(result["command"][1], str(self.modules / "@playwright/test/cli.cjs"))
        self.assertNotIn("--", result["command"])
        self.assertEqual(result["command"][-1], "tests/a.spec.ts")
        self.assertEqual(result["counts"]["expected"], 1)
        self.assertIs(result["terminationConfirmed"], True)
        self.assertIsNone(result["stop"])

    def test_filter_selects_only_the_requested_spec(self):
        # The fixture CLI applies Playwright's real '--' rule; a reintroduced
        # separator selects both fixture specs and fails this behavioural test.
        result, code, _ = self.run_fixture()
        self.assertEqual((result["state"], code), ("passed", 0))
        self.assertEqual(result["counts"], {"expected": 1, "unexpected": 0, "flaky": 0, "skipped": 0})

    def test_profile_dependent_node_shim_is_not_used_after_resolution(self):
        # A shim on PATH becomes unusable once the original profile is gone.
        # Make it the first candidate after setUp has pinned the real Node.
        shim_dir = self.root / "shims"
        shim_dir.mkdir()
        shim = shim_dir / ("node.exe" if os.name == "nt" else "node")
        shim.write_bytes(b"not an executable Node")
        shim.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", "")}):
            self.assertEqual(Path(shutil.which("node")).resolve(), shim.resolve())
            result, code, _ = self.run_fixture()
        self.assertEqual((result["state"], code), ("passed", 0))
        self.assertEqual(Path(result["command"][0]).resolve(), self.node)

    def test_nonzero_exit_is_retained(self):
        result, code, _ = self.run_fixture(exit_code=7)
        self.assertEqual((result["state"], result["exitCode"], code), ("failed", 7, 7))
        self.assertIs(result["terminationConfirmed"], True)

    def test_missing_cli(self):
        (self.modules / "@playwright/test/cli.cjs").unlink()
        result, code, _ = self.run_fixture()
        self.assertEqual((result["state"], result["reason"], result["exitCode"], code), ("not-started", "cli-missing", None, 1))

    def test_missing_browser(self):
        (self.cache / "browser").unlink()
        result, _, _ = self.run_fixture()
        self.assertEqual(result["reason"], "browser-unavailable")
        self.assertIsNone(result["command"])

    def test_incompatible_package(self):
        self.package("playwright-core", {"version": "1.51.0"})
        result, _, _ = self.run_fixture()
        self.assertEqual(result["reason"], "version-mismatch")

    def test_relative_cache_refused(self):
        self.raw["cache"] = "relative"
        result, _, guards = self.run_fixture()
        self.assertEqual((result["reason"], guards), ("browser-cache-unavailable", 0))

    def test_port_blocked_before_launch(self):
        result, _, guards = self.run_fixture(guard_error=pw.NotStarted("port-blocked"))
        self.assertEqual((result["state"], result["reason"], guards), ("not-started", "port-blocked", 1))

    def test_revision_stale(self):
        self.raw["revision"] = "f" * 40
        result, _, guards = self.run_fixture()
        self.assertEqual((result["reason"], guards), ("revision-stale", 0))

    def test_guard_output_must_bind_worktree_and_port(self):
        config = pw.descriptor(self.raw)
        with patch.object(pw, "PORT_GUARD", self.config), patch.object(pw.shutil, "which", return_value="powershell.exe"):
            for path, status, code, expected in [(str(self.worktree), "free", 0, None),
                                                   (str(self.root), "free", 0, "port-guard-unverified"),
                                                   (str(self.worktree), "blocked", 2, "port-blocked")]:
                report = json.dumps({"status": status, "worktreePath": path, "port": config["port"]})
                with patch.object(pw, "probe", return_value=subprocess.CompletedProcess([], code, report, "")):
                    if expected is None:
                        pw.guard(config, {})
                    else:
                        with self.assertRaisesRegex(pw.NotStarted, expected):
                            pw.guard(config, {})


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"),
                     "native Windows PowerShell guard required")
class RealPowerShellPortGuardTests(unittest.TestCase):
    """The -Json guard output must survive a non-ASCII worktree path."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worktree = Path(temp.name).resolve() / "ворктри-испытание"
        self.worktree.mkdir()

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_non_ascii_worktree_path_round_trips_through_real_guard(self):
        config = {"worktree": str(self.worktree), "port": self.free_port()}
        try:
            # Before ASCII-safe serialization the OEM-encoded stdout replaced
            # every Cyrillic code point with '?', so guard() refused a free port
            # with port-guard-unverified. A refusal here is a real regression.
            self.assertIsNone(pw.guard(config, dict(os.environ)))
        except pw.NotStarted as error:
            if error.reason == "port-guard-unavailable":
                self.skipTest("native guard blocked by the local execution policy")
            raise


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
