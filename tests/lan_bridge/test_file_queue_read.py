"""Offline path and size contracts for queue reads."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "lan_bridge"))
import file_queue as queue  # noqa: E402


class QueueReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.base = self.root / "queue"
        self.base.mkdir()
        self.job = "a" * 32
        self.target = self.base / f"{self.job}.json"

    def test_publish_uses_exclusive_descriptor_and_resolves_both_paths_once(self):
        with patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve, \
                patch.object(Path, "open", side_effect=AssertionError("reopened temporary")):
            self.assertEqual(queue.publish(self.base, self.job, b"one"), self.target)
        self.assertEqual([c.args[0] for c in resolve.call_args_list], [self.base, self.target])
        with self.assertRaises(queue.JobExistsError):
            queue.publish(self.base, self.job, b"two")
        self.assertEqual(self.target.read_bytes(), b"one")
        self.assertEqual(list(self.base.iterdir()), [self.target])

    def test_resolves_base_once_and_checks_target(self):
        self.target.write_bytes(b"ok")
        with patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve:
            self.assertEqual(queue.read(self.base, self.job, 2), b"ok")
        self.assertEqual([c.args[0] for c in resolve.call_args_list], [self.base, self.target])

    def test_alias_and_limits(self):
        self.target.write_bytes(b"ok")
        alias = self.base / ".." / "queue"
        self.assertEqual(queue.read(str(alias), self.job, 2), b"ok")
        with self.assertRaises(queue.SizeLimitError):
            queue.read(alias, self.job, 1)
        with patch.object(Path, "open", return_value=io.BytesIO(b"ok!")):
            with self.assertRaises(queue.SizeLimitError):
                queue.read(alias, self.job, 2)

    def test_validation_and_missing_files(self):
        with self.assertRaises(ValueError):
            queue.read(self.base, "invalid", True)
        with self.assertRaises(queue.InvalidJobIdError):
            queue.read(self.base, "invalid")
        for base in (self.base, self.root / "absent"):
            with self.assertRaises(queue.JobNotFoundError):
                queue.read(base, self.job)
        self.target.touch()
        with patch.object(Path, "open", side_effect=PermissionError):
            with self.assertRaises(queue.JobNotFoundError):
                queue.read(self.base, self.job)

    def test_outside_file_link(self):
        outside = self.root / "outside"
        outside.write_bytes(b"secret")
        try:
            self.target.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("File symlink privilege unavailable")
            raise
        with self.assertRaises(queue.UnsafePathError):
            queue.read(self.base, self.job)

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_root_and_escaping_target(self):
        import _winapi

        alias = self.root / "alias"
        _winapi.CreateJunction(str(self.base), str(alias))
        other = "b" * 32
        (self.base / f"{other}.json").write_bytes(b"ok")
        self.assertEqual(queue.read(str(alias), other), b"ok")
        outside = self.root / "outside"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(self.target))
        for base in (self.base, alias):
            with self.assertRaises(queue.UnsafePathError):
                queue.read(base, self.job)
