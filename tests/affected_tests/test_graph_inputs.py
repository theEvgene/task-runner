"""Source-only previews for sibling inputs reached through imported helpers."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from affected_tests import select_affected


class GraphInputsTests(unittest.TestCase):
    def check_sibling(self, helper, source, test, consumer):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for area in ("feature", "other"):
                for path, content in (
                    (f"scripts/{area}/config.json", "{}"),
                    (f"scripts/{area}/{helper}", source),
                    (f"tests/{area}/{test}", consumer.replace("AREA", area)),
                ):
                    file = root / path
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text(content, encoding="utf-8")

            for area in ("feature", "other"):
                with self.subTest(area=area):
                    plan = select_affected(root, [f"scripts/{area}/config.json"])
                    self.assertEqual(
                        [path for suite in plan["selected_suites"] for path in suite["test_files"]],
                        [f"tests/{area}/{test}"],
                    )

    def test_python_sibling_config(self):
        self.check_sibling(
            "loader.py",
            'from pathlib import Path\nconfig = Path(__file__).resolve().with_name("config.json").read_text()',
            "test_runner.py",
            "from scripts.AREA.loader import config",
        )

    def test_node_sibling_fixture(self):
        self.check_sibling(
            "loader.mjs",
            'import { readFileSync } from "node:fs";\n'
            'export const config = readFileSync(new URL("config.json", import.meta.url));',
            "runner.test.mjs",
            'import "../../scripts/AREA/loader.mjs";',
        )
