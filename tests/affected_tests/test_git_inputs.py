import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from affected_tests_git import changed_files
from affected_tests_timing import _timing_only_paths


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
