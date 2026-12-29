import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.affected_tests_selection import select_affected


class FreshBaseSelectionTests(unittest.TestCase):
    def test_child_programs_select_only_their_consumers(self):
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for area in ("scripts", "tests"):
                relative = Path(area) / "fresh_base"
                shutil.copytree(repo / relative, root / relative)
            bridge = root / "scripts" / "lan_bridge" / "lan_bridge.py"
            bridge.parent.mkdir()
            bridge.touch()
            fresh = "fresh-base.test.mjs"
            movement = "movement.test.mjs"
            both = {fresh, movement}
            scripts = root / "scripts" / "fresh_base"
            unrelated = scripts / "unrelated.mjs"
            unrelated.touch()
            for source, expected in (
                (scripts / "import-base.mjs", both),
                (scripts / "lenovo-base-export.mjs", both),
                (scripts / "request-base.mjs", both),
                (scripts / "create-worktree.mjs", {fresh}),
                (scripts / "request-tip.mjs", {movement}),
                (scripts / "lenovo-tip-read.mjs", {movement}),
                (scripts / "preflight.mjs", {movement}),
                (scripts / "lib.mjs", both | {"bundle-metadata.test.mjs"}),
                (bridge, both | {"bridge-client.test.mjs"}),
                (unrelated, set()),
            ):
                with self.subTest(source=source.name):
                    plan = select_affected(root, [source.relative_to(root).as_posix()])
                    self.assertEqual(
                        {Path(t).name for s in plan["selected_suites"] for t in s["test_files"]},
                        expected,
                    )
