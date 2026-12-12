"""Desktop shortcut policy on disposable paths; native COM tested separately."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
import desktop_worker as dw


from worker_rollout_fixtures import fake_links, checkout


class DesktopTests(unittest.TestCase):
    io = staticmethod(fake_links)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="desktop-worker-222-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = checkout(self.root / "canonical", "https://example.invalid/team/task-runner.git")
        self.desktop = self.root / "Desktop"
        self.desktop.mkdir()
        self.folder = self.desktop / "Worker"

    def link(self, path, target, args="", cwd=None):
        self.io("save", path=str(path), target=str(target), arguments=args,
                workingDirectory=str(cwd or self.root))
        return path.read_bytes()

    def sync(self):
        return dw.synchronize(self.checkout, desktop=self.desktop, io=self.io)

    def test_create_update_delete_and_idempotent_readback(self):
        old = checkout(self.root / "old-checkout", "https://example.invalid/team/task-runner.git")
        other = checkout(self.root / "unrelated", "https://example.invalid/other/task-runner.git")
        self.folder.mkdir()
        self.link(self.folder / "1 - Start Worker.lnk", old / "scripts/lenovo_worker/Start-Worker.bat")
        self.link(self.folder / "legacy.lnk", old / "scripts/lenovo_worker/Launch-Worker.bat")
        self.link(self.desktop / "old worker.lnk", self.checkout / "scripts/lenovo_worker/Launch-Worker.bat")
        foreign = self.desktop / "Start Worker.lnk"
        raw = self.link(foreign, other / "scripts/lenovo_worker/Start-Worker.bat")
        foreign_args = self.desktop / "foreign args.lnk"
        raw_args = self.link(foreign_args, self.root / "unrelated.exe",
                             str(self.checkout / "scripts/lenovo_worker/Start-Worker.bat"))
        result = self.sync()
        self.assertEqual(result["state"], "verified", result)
        self.assertEqual(set(result["created"]), {"2 - Stop Worker.lnk", "3 - Queue Status.lnk"})
        self.assertEqual(result["updated"], ["1 - Start Worker.lnk"])
        self.assertEqual(set(result["deleted"]), {str(Path("Worker") / "legacy.lnk"), "old worker.lnk"})
        self.assertEqual(foreign.read_bytes(), raw)
        self.assertEqual(foreign_args.read_bytes(), raw_args)
        self.assertEqual({p.name for p in self.folder.iterdir()}, set(dw.ENTRIES))
        for name, script in dw.ENTRIES.items():
            link = self.io("read", path=str(self.folder / name))
            self.assertEqual(Path(link["target"]), self.checkout / "scripts" / "lenovo_worker" / script)
            self.assertEqual(Path(link["workingDirectory"]), self.checkout)
            self.assertEqual(link["arguments"], "")
        second = self.sync()
        self.assertEqual(second["state"], "verified", second)
        self.assertEqual(set(second["unchanged"]), set(dw.ENTRIES))
        self.assertEqual(second["created"] + second["updated"] + second["deleted"], [])

    def test_foreign_worker_folder_refuses_before_mutation(self):
        self.folder.mkdir()
        foreign = self.folder / "1 - Start Worker.lnk"
        raw = self.link(foreign, self.root / "other.exe")
        old = self.desktop / "old.lnk"
        old_raw = self.link(old, self.checkout / "scripts/lenovo_worker/Launch-Worker.bat")
        result = self.sync()
        self.assertEqual(result["state"], "refused", result)
        self.assertEqual(result["reason"], "worker-folder-conflict")
        self.assertEqual(foreign.read_bytes(), raw)
        self.assertEqual(old.read_bytes(), old_raw)
        self.assertEqual({p.name for p in self.folder.iterdir()}, {foreign.name})

    def test_cmd_arguments_only_literal_owned_script(self):
        # A local fixture stands in for the trusted cmd.exe identity; it is
        # never executed. Quoted argument matching alone does not authorize an exe.
        from unittest.mock import patch
        sysroot = self.root / "Windows"
        cmd = sysroot / "System32" / "cmd.exe"
        cmd.parent.mkdir(parents=True)
        cmd.write_bytes(b"fixture")
        script = self.checkout / "scripts/lenovo_worker/Launch-Worker.bat"
        old = self.desktop / "cmd worker.lnk"
        self.link(old, cmd, f'/d /c ""{script}""')
        foreign = self.desktop / "cmd other.lnk"
        raw = self.link(foreign, cmd, f'/c echo "{script}"')
        with patch.dict(os.environ, {"SystemRoot": str(sysroot)}):
            result = self.sync()
        self.assertEqual(result["state"], "verified", result)
        self.assertEqual(result["deleted"], [old.name])
        self.assertEqual(foreign.read_bytes(), raw)


@unittest.skipUnless(os.name == "nt", "Windows Shell Link COM required")
class NativeDesktopTests(DesktopTests):
    io = staticmethod(dw.native)

    @unittest.skip("command interpreter file identity is covered by the portable fixture")
    def test_cmd_arguments_only_literal_owned_script(self):
        pass


if __name__ == "__main__":
    unittest.main()
