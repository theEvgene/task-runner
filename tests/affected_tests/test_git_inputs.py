import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests_git import changed_files
from affected_tests_timing import _timing_only_paths, _timing_patch_is_pure


class GitInputs(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), "-c", "user.name=Fixture",
             "-c", "user.email=test@example.invalid", *args],
            stderr=subprocess.PIPE,
        ).decode().strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q")
        self.hook = "scripts/t_git/cli.py"
        self.path = self.root / self.hook
        self.path.parent.mkdir(parents=True)
        self.path.write_text("run()\n")
        for name in ("old", "delete"):
            (self.root / name).write_text(name)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.remote = "refs/remotes/origin/main"

    def test_diverged_branch_and_dirty_union(self):
        self.git("switch", "-qc", "upstream")
        self.git("rm", "-q", "old")
        self.git("commit", "-qm", "upstream")
        self.git("update-ref", self.remote, "HEAD")
        self.git("switch", "-qc", "topic", self.base)
        self.git("rm", "-q", "delete")
        self.git("commit", "-qm", "topic")
        self.assertEqual(changed_files(self.root), ["delete"])
        self.git("mv", "old", "new name")
        self.path.write_text("edit()\n")
        (self.root / "extra").touch()
        expected = {"delete", "old", "new name", self.hook, "extra"}
        for args in ((), (self.base, "HEAD")):
            self.assertCountEqual(changed_files(self.root, *args), expected)

    def test_invalid_bases(self):
        with self.assertRaises(ValueError):
            changed_files(self.root)
        self.git("tag", "duplicate")
        self.git("branch", "duplicate")
        with self.assertRaises(ValueError):
            changed_files(self.root, "duplicate", "HEAD")

    def test_dirty_logic_blocks_timing_shortcut_even_when_reverted(self):
        self.git("update-ref", self.remote, "HEAD")
        content = "run()\nrecord_event()\n"
        self.path.write_text(content)
        self.git("commit", "-qam", "logging")
        self.assertEqual(_timing_only_paths(self.root, [self.hook]), {self.hook})
        self.path.write_text("other()\n")
        self.git("add", ".")
        self.path.write_text(content)
        for kwargs in ({}, dict(base=self.base, head="HEAD")):
            self.assertFalse(_timing_only_paths(self.root, [self.hook], **kwargs))

    def test_javascript_operators_inside_hunks_are_not_file_headers(self):
        hook = "scripts/t-jira.mjs"
        path = self.root / hook
        initial = "--counter;\n-- counter;\n"
        path.write_text(initial)
        self.git("add", hook)
        self.git("commit", "-qm", "counters")
        self.git("update-ref", self.remote, "HEAD")
        logged = initial + "recordTimingEvent();\n"
        path.write_text(logged)
        self.git("commit", "-qam", "timing")
        for dirty in ("++counter;\n", "++ counter;\n", ""):
            with self.subTest(addition=dirty):
                path.write_text(logged + dirty)
                expected = set() if dirty else {hook}
                self.assertEqual(_timing_only_paths(self.root, [hook]), expected)
        for line in initial.splitlines(keepends=True):
            with self.subTest(deletion=line):
                path.write_text(logged.replace(line, ""))
                self.assertFalse(_timing_only_paths(self.root, [hook]))
        path.write_text(logged + "recordTimingEvent();\n")
        self.assertEqual(_timing_only_paths(self.root, [hook]), {hook})

    def test_only_complete_passive_calls_can_narrow(self):
        def patch(code):
            return "@@ -0,0 +1 @@\n" + "".join("+" + line + "\n" for line in code.splitlines())

        for call in ("recordTimingEvent();", "recordTimingEvent(\n  'ok', {}\n);",
                     "import { recordTimingEvent } from './t_jira/timings.mjs';\nrecordTimingEvent();",
                     "record_event(\n  'ok', {}\n)", "record_from_log('x', {})"):
            with self.subTest(clean=call):
                self.assertTrue(_timing_patch_is_pure(patch(call)))

        committed = patch("recordTimingEvent();")
        for code in ("++counter; recordTimingEvent();", "recordTimingEvent(\n++counter\n);",
                     "import { recordTimingEvent } from './other-timings.mjs';\nrecordTimingEvent();",
                     "recordTimingEvent(); mutate();", "recordTimingEvent(mutate());",
                     "recordTimingEvent(\n  {x: counter++}\n);", "recordTimingEvent(obj.value);",
                     "recordTimingEvent(`${mutate()}`);", "timingStarted = mutate();",
                     "record_event(x := mutate())", "record_event('x'); mutate()",
                     "record_event(\n  mutate()\n)", "record_event(f'{mutate()}')"):
            with self.subTest(mixed=code):
                self.assertFalse(_timing_patch_is_pure(committed + patch(code)))
        self.assertFalse(_timing_patch_is_pure(patch("recordTimingEvent(") + patch(");")))

    def test_timing_insert_before_conditional_throw_keeps_normal_graph(self):
        hook = "scripts/t-jira.mjs"
        path = self.root / hook
        original = 'if (tooLarge)\n  throw new Error("Chunk exceeds output limit");\n'
        path.write_text(original)
        self.git("add", hook)
        self.git("commit", "-qm", "conditional")
        self.git("update-ref", self.remote, "HEAD")
        path.write_text(original.replace("  throw", "  recordTimingEvent({});\n  throw"))
        self.assertFalse(_timing_only_paths(self.root, [hook]))
        self.git("commit", "-qam", "unsafe insertion")
        self.assertFalse(_timing_only_paths(self.root, [hook]))
        path.write_text(path.read_text() + "recordTimingEvent({});\n")
        self.assertFalse(_timing_only_paths(self.root, [hook]))
