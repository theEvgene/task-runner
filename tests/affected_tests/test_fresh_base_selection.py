import tempfile
import unittest
from pathlib import Path

from scripts.affected_tests_selection import select_affected


class FreshBaseSelectionTests(unittest.TestCase):
    def test_script_path_inputs_select_only_their_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / "scripts" / "fresh_base"
            tests = root / "tests" / "fresh_base"
            scripts.mkdir(parents=True)
            tests.mkdir(parents=True)
            consumer = tests / "fresh-base.test.mjs"
            consumer.write_text(
                'cli(scriptPath("import-base.mjs"));\n'
                'cli(scriptPath("lenovo-base-export.mjs"));\n',
                encoding="utf-8",
            )
            (tests / "other.test.mjs").touch()
            expected = [consumer.relative_to(root).as_posix()]
            for name, files in (
                ("import-base", expected),
                ("lenovo-base-export", expected),
                ("request-tip", []),
            ):
                with self.subTest(name=name):
                    source = scripts / f"{name}.mjs"
                    source.touch()
                    plan = select_affected(root, [source.relative_to(root).as_posix()])
                    self.assertEqual(
                        [t for s in plan["selected_suites"] for t in s["test_files"]],
                        files,
                    )
