"""Offline pending scan contracts."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "lenovo_worker"))
import job_ownership as ownership


class PendingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.queue = Path(tmp.name)
        self.jobs = self.queue / "jobs"
        self.results = self.queue / "results"
        self.jobs.mkdir()
        self.results.mkdir()
        self.names = [c * 32 + ".json" for c in "abc"]
        for name in reversed(self.names):
            (self.jobs / name).touch()

    def scan(self):
        return ownership.pending(self.queue)

    def test_job_name_requires_exact_ascii_hex_and_literal_suffix(self):
        stem = "0123456789abcdef" * 2
        self.assertIs(ownership._job_name(stem + ".json"), True)
        for name in (stem + "0.json", stem + "xjson", stem + ".json\n",
                     "\u0660" + stem[1:] + ".json", stem[:-1] + "F.json"):
            with self.subTest(name=name):
                self.assertIs(ownership._job_name(name), False)

    def test_exact_hits_and_order(self):
        for name in ("bad.json", "f" * 31 + ".json", "A" * 32 + ".json",
                     "g" * 32 + ".json", "d" * 32 + ".JSON"):
            (self.jobs / name).touch()
        (self.jobs / ("e" * 32 + ".json")).mkdir()
        (self.results / self.names[1]).touch()
        with patch.object(Path, "exists", autospec=True, side_effect=Path.exists) as probe:
            self.assertEqual(self.scan(), ["a" * 32, "c" * 32])
            self.assertEqual([c.args[0].name for c in probe.call_args_list],
                             self.names[::2])

    def test_case_and_directory_use_native_exists(self):
        (self.results / self.names[0].upper()).touch()
        (self.results / self.names[1]).mkdir()
        expected = [n[:32] for n in self.names if not (self.results / n).exists()]
        with patch.object(Path, "exists", autospec=True, side_effect=Path.exists) as probe:
            self.assertEqual(self.scan(), expected)
            self.assertEqual(probe.call_count, 3)

    def test_link_metadata_follows_jobs_only(self):
        job, result = MagicMock(), MagicMock()
        job.name = result.name = self.names[0]
        job.is_file.return_value = True
        result.is_file.return_value = False
        with patch.object(ownership.os, "scandir") as scan:
            scan.return_value.__enter__.side_effect = [iter([job]), iter([result])]
            self.assertEqual(self.scan(), ["a" * 32])
        job.is_file.assert_called_once_with()
        result.is_file.assert_called_once_with(follow_symlinks=False)

    def test_links(self):
        target = self.queue / "target"
        target.touch()
        try:
            (self.results / self.names[0]).symlink_to(target)
        except OSError as error:
            self.skipTest(str(error))
        (self.results / self.names[1]).symlink_to(self.queue / "missing")
        (self.jobs / self.names[2]).unlink()
        (self.jobs / self.names[2]).symlink_to(target)
        self.assertEqual(self.scan(), ["b" * 32, "c" * 32])

    def test_listing_errors(self):
        (self.results / self.names[0]).touch()
        real = ownership.os.scandir
        for directory in (self.jobs, self.results):
            def scan(path):
                if path == directory:
                    raise PermissionError()
                return real(path)
            with patch.object(ownership.os, "scandir", side_effect=scan):
                self.assertEqual(self.scan(), ["b" * 32, "c" * 32])

    def test_publication_after_listing_and_deletion_next_scan(self):
        old = self.results / self.names[0]
        old.touch()
        completed = ownership._completed

        def race(results, names):
            seen = completed(results, names)
            old.unlink()
            (results / self.names[1]).touch()
            return seen

        with patch.object(ownership, "_completed", race):
            self.assertEqual(self.scan(), ["c" * 32])
        self.assertEqual(self.scan(), ["a" * 32, "c" * 32])
