"""Focused graph contracts for minimal sound Jira ensure/create selection."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from affected_tests import select_affected  # noqa: E402

PROTOCOL = "scripts/jira_protocol/protocol.mjs"
GUARDS = "scripts/jira_protocol/create-guards.mjs"
ENSURE = "scripts/jira_protocol/operations-ensure.mjs"
EPIC = "scripts/jira_protocol/operations-epic.mjs"
STORE = "scripts/t-jira-store.mjs"
NORMALIZE = "scripts/t-jira-registry-normalize.mjs"
CLI = "scripts/t-jira.mjs"

ENSURE_TEST = "tests/t_jira/ensure.test.mjs"
GUARDS_TEST = "tests/jira_protocol/jira-create-guards.test.mjs"
EPIC_TEST = "tests/jira_protocol/jira-protocol-epic.test.mjs"
PACKAGE_TESTS = {
    "tests/jira_protocol_skills/legacy-migration.test.mjs",
    "tests/jira_protocol_skills/skill-contract.test.mjs",
    "tests/two_host_rollout/t-jira-bridge-manifest.test.mjs",
}


class JiraEnsureCreateSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.write(PROTOCOL, "export const protocol = 1;\n")
        self.write(
            GUARDS,
            'import { protocol } from "./protocol.mjs";\nexport const guards = protocol;\n',
        )
        self.write(
            ENSURE,
            'import { guards } from "./create-guards.mjs";\n'
            'import { protocol } from "./protocol.mjs";\n'
            "export const ensure = guards + protocol;\n",
        )
        self.write(
            EPIC,
            'import { guards } from "./create-guards.mjs";\nexport const epic = guards;\n',
        )
        self.write(
            STORE,
            'import { ensure } from "./jira_protocol/operations-ensure.mjs";\n'
            "export const operationStore = ensure;\n",
        )
        self.write(
            NORMALIZE,
            'import { guards } from "./jira_protocol/create-guards.mjs";\n'
            'import { operationStore } from "./t-jira-store.mjs";\n'
            "export const normalize = guards || operationStore;\n",
        )
        self.write(
            CLI,
            'import { operationStore } from "./t-jira-store.mjs";\n'
            'import { normalize } from "./t-jira-registry-normalize.mjs";\n'
            "export const cli = [operationStore, normalize];\n",
        )
        self.write(
            ENSURE_TEST,
            'import { operationStore } from "../../scripts/t-jira-store.mjs";\n'
            'spawnSync(process.execPath, ["scripts/t-jira.mjs", "ensure"]);\n',
        )
        self.write(
            GUARDS_TEST,
            'import { guards } from "../../scripts/jira_protocol/create-guards.mjs";\n',
        )
        self.write(
            EPIC_TEST,
            'import { epic } from "../../scripts/jira_protocol/operations-epic.mjs";\n',
        )
        for path in PACKAGE_TESTS:
            self.write(path, "// installed-package membership is enumerated at runtime\n")
        for path in (
            "tests/t_jira/unrelated.test.mjs",
            "tests/jira_protocol/unrelated.test.mjs",
            "tests/jira_protocol_skills/unrelated.test.mjs",
            "tests/two_host_rollout/unrelated.test.mjs",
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

    def test_ensure_change_selects_only_exact_consumers_and_package_checks(self) -> None:
        self.assertEqual(self.selected(ENSURE), PACKAGE_TESTS | {ENSURE_TEST})
        self.assertEqual(self.selected(STORE), PACKAGE_TESTS | {ENSURE_TEST})
        self.assertEqual(self.selected(NORMALIZE), PACKAGE_TESTS | {ENSURE_TEST})
        self.assertEqual(self.selected(CLI), PACKAGE_TESTS | {ENSURE_TEST})

    def test_create_guards_select_every_real_consumer_but_no_sibling_tests(self) -> None:
        expected = PACKAGE_TESTS | {GUARDS_TEST, EPIC_TEST, ENSURE_TEST}
        self.assertEqual(self.selected(GUARDS), expected)
        self.assertEqual(self.selected(EPIC), PACKAGE_TESTS | {EPIC_TEST})

    def test_shared_protocol_reaches_all_consumers_without_suite_expansion(self) -> None:
        self.assertEqual(
            self.selected(PROTOCOL),
            PACKAGE_TESTS | {GUARDS_TEST, EPIC_TEST, ENSURE_TEST},
        )
        self.assertNotIn("tests/t_jira/unrelated.test.mjs", self.selected(PROTOCOL))
        self.assertNotIn(
            "tests/jira_protocol/unrelated.test.mjs", self.selected(PROTOCOL)
        )

    def test_mixed_ensure_create_change_is_the_exact_union(self) -> None:
        self.assertEqual(
            self.selected(ENSURE, GUARDS),
            PACKAGE_TESTS | {GUARDS_TEST, EPIC_TEST, ENSURE_TEST},
        )

    def test_unimported_or_deleted_protocol_module_keeps_package_checks_only(self) -> None:
        future = "scripts/jira_protocol/ensure-future.mjs"
        self.write(future, "export const future = 1;\n")
        self.assertEqual(self.selected(future), PACKAGE_TESTS)
        (self.root / future).unlink()
        self.assertEqual(self.selected(future), PACKAGE_TESTS)

    def test_deleted_ensure_and_guards_keep_their_consumers(self) -> None:
        (self.root / ENSURE).unlink()
        self.assertEqual(self.selected(ENSURE), PACKAGE_TESTS | {ENSURE_TEST})
        (self.root / GUARDS).unlink()
        self.assertEqual(
            self.selected(GUARDS),
            PACKAGE_TESTS | {GUARDS_TEST, EPIC_TEST, ENSURE_TEST},
        )


if __name__ == "__main__":
    unittest.main()
