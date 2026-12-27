"""Directory notifications are hints only. Polling remains the fallback."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "lenovo_worker"))
import job_ownership


class WatchTests(unittest.TestCase):
    def test_missing_directory_preserves_poll(self):
        with tempfile.TemporaryDirectory() as root, patch.object(time, "sleep") as sleep:
            with job_ownership.watch_jobs(Path(root) / "missing") as wait:
                wait(1.25)
            sleep.assert_called_once_with(1.25)

    @unittest.skipUnless(os.name == "nt", "Windows notification API")
    def test_rename_between_scan_and_wait_wakes_and_rearms(self):
        with tempfile.TemporaryDirectory() as root:
            jobs = Path(root)
            for i in range(2):
                temp = jobs / "staging.tmp"
                temp.write_bytes(b"invalid")
                with job_ownership.watch_jobs(jobs) as wait:
                    temp.rename(jobs / f"{i:032x}.json")
                    start = time.monotonic()
                    wait(5)
                    self.assertLess(time.monotonic() - start, 3)
