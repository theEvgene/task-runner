"""Focused selection contracts for scripts/t_jira bridge runtime changes."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402

BRIDGE_ROUTE = "scripts/t_jira/bridge-route.mjs"
BRIDGE_CLIENT = "scripts/t_jira/bridge-client.mjs"
BRIDGE_RUNNER = "scripts/t_jira/bridge_runner.py"
BRIDGE_ENTRY = "scripts/t-jira-bridge.mjs"
CLI = "scripts/t-jira.mjs"
DIAGNOSTICS = "scripts/t-jira-diagnostics.mjs"
AUTH_READINESS = "scripts/t-jira-auth-readiness.mjs"
ASSESS = "scripts/two_host_rollout/skills-assess.mjs"

CLI_TEST = "tests/t_jira/cli-contract.test.mjs"
BRIDGE_ROUTE_TEST = "tests/t_jira/bridge-route.test.mjs"
DIAGNOSTICS_TEST = "tests/t_jira/diagnostics-cli.test.mjs"
AUTH_TEST = "tests/t_jira/auth-local-state.test.mjs"
TRANSPORT_TEST = "tests/lan_bridge/test_t_jira_bridge_transport.py"
PACKAGE_TESTS = {
    "tests/jira_protocol_skills/skill-contract.test.mjs",
    "tests/jira_protocol_skills/legacy-migration.test.mjs",
    "tests/two_host_rollout/t-jira-bridge-manifest.test.mjs",
}
COPY_FIXTURES = {
    "tests/two_host_rollout/apply-host.test.mjs",
    "tests/two_host_rollout/apply-host-skills.test.mjs",
    "tests/two_host_rollout/diagnose-checkouts.test.mjs",
    "tests/two_host_rollout/diagnose-host-role.test.mjs",
    "tests/two_host_rollout/dual-scenario.test.mjs",
    "tests/two_host_rollout/lenovo-revision-marker.test.mjs",
}


class JiraBridgeSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

        self.write(BRIDGE_CLIENT, "export const client = 1;\n")
        self.write(
            BRIDGE_ROUTE,
            'import { client } from "./bridge-client.mjs";\n'
            "export const route = client;\n",
        )
        self.write(BRIDGE_RUNNER, "HELPER = 'bridge'\n")
        self.write(
            BRIDGE_ENTRY,
            'import { route } from "./t_jira/bridge-route.mjs";\n'
            "export const bridge = route;\n",
        )
        self.write(
            DIAGNOSTICS,
            'import { route } from "./t_jira/bridge-route.mjs";\n'
            "export const diagnostics = route;\n",
        )
        self.write(
            AUTH_READINESS,
            "export const readiness = 1;\n",
        )
        self.write(
            CLI,
            'import { bridge } from "./t-jira-bridge.mjs";\n'
            'import { diagnostics } from "./t-jira-diagnostics.mjs";\n'
            'import { readiness } from "./t-jira-auth-readiness.mjs";\n'
            "export const cli = [bridge, diagnostics, readiness];\n",
        )
        self.write(
            ASSESS,
            "export const T_JIRA_BRIDGE_RUNTIME = [\n"
            f'  "{BRIDGE_ROUTE}",\n'
            f'  "{BRIDGE_CLIENT}",\n'
            f'  "{BRIDGE_RUNNER}",\n'
            "];\nexport const collect = (paths) => paths;\n",
        )

        self.write(
            BRIDGE_ROUTE_TEST,
            'import { route } from "../../scripts/t_jira/bridge-route.mjs";\n',
        )
        self.write(
            DIAGNOSTICS_TEST,
            'import { diagnostics } from "../../scripts/t-jira-diagnostics.mjs";\n',
        )
        self.write(
            AUTH_TEST,
            'import { readiness } from "../../scripts/t-jira-auth-readiness.mjs";\n',
        )
        self.write(
            CLI_TEST,
            'import { cli } from "../../scripts/t-jira.mjs";\n',
        )
        self.write(TRANSPORT_TEST, f'HELPER = "{BRIDGE_RUNNER}"\n')

        self.write(
            "tests/jira_protocol_skills/skill-contract.test.mjs",
            'export const runtime = [\n'
            f'  "{BRIDGE_ROUTE}",\n'
            f'  "{BRIDGE_CLIENT}",\n'
            f'  "{BRIDGE_RUNNER}",\n'
            "];\n",
        )
        for path in PACKAGE_TESTS - {
            "tests/jira_protocol_skills/skill-contract.test.mjs"
        }:
            self.write(
                path,
                'import { collect } from "../../scripts/two_host_rollout/skills-assess.mjs";\n'
                "export const packaged = collect;\n",
            )

        for path in COPY_FIXTURES:
            if path.endswith("lenovo-revision-marker.test.mjs"):
                content = (
                    'import { cpSync } from "node:fs";\n'
                    'for (const rel of ["scripts/t-jira.mjs"]) {\n'
                    "  cpSync(join(repoRoot, rel), dest, { recursive: true });\n"
                    "}\n"
                )
            elif path.endswith("diagnose-checkouts.test.mjs"):
                content = (
                    'const launcher = "scripts/t-jira.mjs";\n'
                    "export const fixture = launcher;\n"
                )
            else:
                content = (
                    'import { collect } from "../../scripts/two_host_rollout/skills-assess.mjs";\n'
                    'const runtime = "scripts/t-jira.mjs";\n'
                    "export const fixture = [collect, runtime];\n"
                )
            self.write(path, content)

        for path in (
            "tests/t_jira/unrelated.test.mjs",
            "tests/jira_protocol_skills/unrelated.test.mjs",
            "tests/two_host_rollout/unrelated.test.mjs",
            "tests/lan_bridge/test_unrelated.py",
        ):
            self.write(path, "// unrelated same-suite test\n")

    def write(self, path: str, content: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def selected(self, *changed: str) -> set[str]:
        plan = select_affected(self.root, list(changed))
        self.assertEqual(plan["selected_heavy_checks"], [])
        return {
            file
            for suite in plan["selected_suites"]
            for file in suite["test_files"]
        }

    def test_bridge_modules_select_focused_consumers_not_copy_fixtures(self) -> None:
        route_expected = PACKAGE_TESTS | {
            BRIDGE_ROUTE_TEST,
            DIAGNOSTICS_TEST,
            CLI_TEST,
            TRANSPORT_TEST,
        }
        self.assertEqual(self.selected(BRIDGE_ROUTE), route_expected)
        self.assertEqual(
            self.selected(BRIDGE_CLIENT),
            route_expected,
        )
        self.assertEqual(
            self.selected(BRIDGE_RUNNER),
            PACKAGE_TESTS | {TRANSPORT_TEST},
        )
        self.assertEqual(
            self.selected(DIAGNOSTICS),
            PACKAGE_TESTS | {DIAGNOSTICS_TEST, CLI_TEST},
        )
        self.assertEqual(
            self.selected(AUTH_READINESS),
            PACKAGE_TESTS | {AUTH_TEST, CLI_TEST},
        )
        for bridge in (BRIDGE_ROUTE, BRIDGE_CLIENT, BRIDGE_RUNNER):
            with self.subTest(bridge=bridge):
                self.assertTrue(COPY_FIXTURES.isdisjoint(self.selected(bridge)))

    def test_deleted_bridge_runtime_keeps_package_and_direct_checks(self) -> None:
        (self.root / BRIDGE_ROUTE).unlink()
        expected_route = PACKAGE_TESTS | {
            BRIDGE_ROUTE_TEST,
            DIAGNOSTICS_TEST,
            CLI_TEST,
            TRANSPORT_TEST,
        }
        self.assertEqual(self.selected(BRIDGE_ROUTE), expected_route)
        self.assertTrue(COPY_FIXTURES.isdisjoint(self.selected(BRIDGE_ROUTE)))

        (self.root / BRIDGE_RUNNER).unlink()
        self.assertEqual(
            self.selected(BRIDGE_RUNNER),
            PACKAGE_TESTS | {TRANSPORT_TEST},
        )

    def test_new_unconsumed_bridge_module_selects_no_suites(self) -> None:
        future = "scripts/t_jira/bridge-future.mjs"
        self.write(future, "export const future = 1;\n")
        self.assertEqual(self.selected(future), set())

    def test_copy_fixture_with_direct_bridge_dependency_stays_selected(self) -> None:
        expected_route = PACKAGE_TESTS | {
            BRIDGE_ROUTE_TEST,
            DIAGNOSTICS_TEST,
            CLI_TEST,
            TRANSPORT_TEST,
        }
        target = "tests/two_host_rollout/apply-host.test.mjs"
        for direct in (
            'import { route } from "../../scripts/t_jira/bridge-route.mjs";\n',
            'import { readFileSync } from "node:fs";\n'
            'const route = readFileSync("scripts/t_jira/bridge-route.mjs", "utf8");\n',
        ):
            with self.subTest(direct=direct):
                self.write(
                    target,
                    'import { collect } from "../../scripts/two_host_rollout/skills-assess.mjs";\n'
                    'const runtime = "scripts/t-jira.mjs";\n'
                    + direct
                    + "export const fixture = [collect, runtime, route];\n",
                )
                self.assertEqual(
                    self.selected(BRIDGE_ROUTE),
                    expected_route | {target},
                )


if __name__ == "__main__":
    unittest.main()
