"""Mocked Win32 creation-time Job Object and handle inheritance contracts."""
import ctypes as C
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
import operator_spawn as spawn
from operator_config import Refused


class SpawnAbiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.spec = {"command": [sys.executable, "role with space.py", 'arg "quoted"']}

    def test_create_process_uses_atomic_job_list_and_only_stdio_inheritance(self):
        k = Mock()
        spawn.configure(k)
        duplicates = iter((41, 42))
        attributes = {}
        def duplicate(source, handle, target, out, access, inherit, options):
            self.assertTrue(inherit)
            out._obj.value = next(duplicates)
            return True
        def initialize(storage, count, flags, size):
            self.assertEqual(count, 2)
            size._obj.value = 128
            return storage is not None
        def attribute(storage, flags, key, values, size, previous, returned):
            self.assertEqual(size, C.sizeof(values))
            attributes[key] = tuple(values)
            return True
        def create(application, command, pa, ta, inherit, flags, env, cwd, info, child):
            self.assertEqual(application, self.spec["command"][0])
            self.assertEqual(command.value, spawn.subprocess.list2cmdline(self.spec["command"]))
            self.assertTrue(inherit)
            self.assertEqual(flags, 0x0008020C)
            self.assertEqual(attributes, {0x00020002: (41, 42), 0x0002000D: (303,)})
            start = info._obj.startup
            self.assertEqual((start.cb, start.dwFlags), (112, 0x100))
            self.assertEqual((start.hStdInput, start.hStdOutput, start.hStdError), (41, 42, 42))
            child._obj.hProcess, child._obj.hThread = 101, 102
            child._obj.dwProcessId = 54321
            return True
        k.DuplicateHandle.side_effect = duplicate
        k.InitializeProcThreadAttributeList.side_effect = initialize
        k.UpdateProcThreadAttribute.side_effect = attribute
        k.CreateProcessW.side_effect = create
        with patch.dict(sys.modules, {"msvcrt": SimpleNamespace(get_osfhandle=lambda fd: fd)}), \
                patch.object(C, "get_last_error", return_value=122, create=True), \
                (self.root / "worker.log").open("ab") as log:
            child = spawn.spawn(k, 303, self.spec["command"], self.root, log)
        self.assertEqual((child.hProcess, child.hThread, child.dwProcessId), (101, 102, 54321))
        k.DeleteProcThreadAttributeList.assert_called_once()
        self.assertEqual([call.args[0] for call in k.CloseHandle.call_args_list], [42, 41])
        k.ResumeThread.assert_not_called()

    def test_job_name_collision_is_closed_without_reconfiguring_existing_job(self):
        k = Mock()
        k.CreateJobObjectW.return_value = 303
        with patch.object(C, "set_last_error", create=True), \
                patch.object(C, "get_last_error", return_value=183, create=True):
            with self.assertRaisesRegex(Refused, "role-job-name-collision"):
                spawn.create_job(k, spawn.new_name())
        k.SetInformationJobObject.assert_not_called()
        k.CloseHandle.assert_called_once_with(303)


if __name__ == "__main__":
    unittest.main()
