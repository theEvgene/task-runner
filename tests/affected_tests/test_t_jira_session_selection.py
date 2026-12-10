"""Focused graph/runner contract for Jira session-source changes."""

from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests import _run_suite, select_affected  # noqa: E402

SESSION = "scripts/t-jira-session.mjs"
TOKEN = "scripts/jira_protocol/dp-token.mjs"
PROTOCOL = "scripts/jira_protocol/protocol.mjs"
LEGACY_LIST = "scripts/two_host_rollout/skills-assess.mjs"
DIAG_ROLE = "tests/two_host_rollout/diagnose-host-role.test.mjs"
DUAL_STUB = "tests/two_host_rollout/dual-scenario.test.mjs"
CLI = "scripts/t-jira.mjs"
BRIDGE = "scripts/t-jira-bridge.mjs"
RESOLVER = "skills/t-jira/scripts/resolve.ps1"
SIGNED = "tests/lan_bridge/test_t_jira_bridge_transport.py"
TLS = "tests/jira_protocol_skills/system-ca.test.mjs"
PACKAGING = {
    "tests/jira_protocol_skills/skill-contract.test.mjs",
    "tests/jira_protocol_skills/legacy-migration.test.mjs",
    "tests/two_host_rollout/t-jira-bridge-manifest.test.mjs",
}
COPIERS = {
    "tests/two_host_rollout/apply-host.test.mjs",
    "tests/two_host_rollout/apply-host-skills.test.mjs",
}
EXECUTES = {
    "tests/t_jira/session-source.test.mjs",
    "tests/t_jira/bridge-route.test.mjs",
    "tests/jira_protocol_skills/read-fields-skill.test.mjs",
}


class JiraSessionSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write(SESSION, "export const session = 1;\n")
        self.write(BRIDGE, "export const mode = 1;\n")
        self.write(CLI, 'import { session } from "./t-jira-session.mjs";\n'
                        'import { mode } from "./t-jira-bridge.mjs";\n')
        self.write(RESOLVER, "# fixture launcher\n")
        self.write(SIGNED, "# fixture signed job transport\n")
        for path in PACKAGING:
            self.write(path, "// runtime enumerated dynamically\n")
        for path in COPIERS:
            self.write(path, 'const files = ["scripts/t-jira.mjs"];\n')
        self.write(TLS, 'const script = (name) => new URL(`scripts/${name}`, root);\n'
                        'script("t-jira.mjs"); script("t-jira-session.mjs");\n'
                        'const doc = new URL("docs/jira-protocol.md", root);\n')
        self.write("tests/t_jira/session-source.test.mjs",
                   'import { session } from "../../scripts/t-jira-session.mjs";\n'
                   'import { mode } from "../../scripts/t-jira-bridge.mjs";\n')
        for path in EXECUTES - {"tests/t_jira/session-source.test.mjs"}:
            self.write(path, 'const cli = "scripts/t-jira.mjs";\n')
        self.write("docs/jira-protocol.md", "# fixture session docs\n")
        self.write("tests/two_host_rollout/dual-scenario.test.mjs",
                   'const stub = "scripts/t-jira.mjs";\n')
        self.write("tests/lan_bridge/test_unrelated.py", "# unrelated\n")
        self.write("tests/t_jira/unrelated.test.mjs", "// unrelated\n")
        self.write("tests/t_gitlab/test_unrelated.py", "# unrelated\n")

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def selected(self, *changes):
        plan = select_affected(self.root, list(changes))
        self.assertEqual(plan["selected_heavy_checks"], [])
        return {file for suite in plan["selected_suites"] for file in suite["test_files"]}

    def test_session_change_selects_real_consumers_not_fixture_copiers(self):
        self.assertEqual(self.selected(SESSION), PACKAGING | EXECUTES | {TLS})

    def test_protocol_imports_select_real_consumers_not_transitive_fixture_copiers(self):
        self.write(SESSION, 'import "./jira_protocol/dp-token.mjs";\n')
        self.write(TOKEN, "export {};\n")
        self.write(PROTOCOL, "export {};\n")
        self.write(LEGACY_LIST, 'export const LEGACY_RUNTIME_FILES = ["scripts/jira_protocol/protocol.mjs"];\n')
        self.write(DIAG_ROLE, 'import "../../scripts/two_host_rollout/skills-assess.mjs";\n')
        self.write(DUAL_STUB, 'const files = ["scripts/t-jira.mjs", "scripts/jira_protocol/protocol.mjs"];\n')
        self.write("tests/t_jira/token-auth.test.mjs", 'import "../../scripts/jira_protocol/dp-token.mjs";\n')
        direct = "tests/two_host_rollout/apply-host.test.mjs"
        self.write(direct, 'const files = ["scripts/t-jira.mjs", "scripts/jira_protocol/protocol.mjs"];\n')
        self.assertEqual(self.selected(TOKEN),
                         PACKAGING | EXECUTES | {"tests/t_jira/token-auth.test.mjs"})
        self.assertEqual(self.selected(PROTOCOL), PACKAGING | {direct, DIAG_ROLE})

    def test_package_addition_and_deletion_select_only_package_consumers(self):
        future = "scripts/t-jira-future.mjs"
        self.write(future, "export {};\n")
        self.assertEqual(self.selected(future), PACKAGING)
        (self.root / future).unlink()
        self.assertEqual(self.selected(future), PACKAGING)

    def test_launcher_and_mode_changes_keep_signed_fixture(self):
        self.assertEqual(self.selected(RESOLVER), PACKAGING | {SIGNED})
        self.assertEqual(self.selected(BRIDGE), PACKAGING | EXECUTES | {SIGNED})

    def test_copied_cli_and_docs_keep_direct_inputs(self):
        self.assertEqual(self.selected(CLI), PACKAGING | COPIERS | (EXECUTES - {"tests/t_jira/session-source.test.mjs"}) | {TLS})
        self.assertEqual(self.selected("docs/jira-protocol.md"), {TLS})

    def test_deleted_test_does_not_select_empty_suite(self):
        gone = "tests/t_jira/deleted.test.mjs"
        self.assertEqual(select_affected(self.root, [gone])["selected_suites"], [])

    @unittest.skipUnless(shutil.which("node"), "Node required for fixture runner")
    def test_runner_executes_only_selected_file(self):
        target = "tests/t_jira/session-source.test.mjs"
        self.write(target, 'import test from "node:test";\ntest("selected", () => {});\n')
        self.write("tests/t_jira/unrelated.test.mjs", 'throw new Error("must not execute");\n')
        suite, = select_affected(self.root, [target])["selected_suites"]
        result = _run_suite(self.root, suite, sys.executable, shutil.which("node"))
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["test_files"], [target])


if __name__ == "__main__":
    unittest.main()
