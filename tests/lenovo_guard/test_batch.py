"""Offline batch transport and index parity checks."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import lenovo_guard as guard


class BatchTests(unittest.TestCase):
    def test_one_blob_process_preserves_index_order_and_binary_boundaries(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            bad = b"Register-ScheduledTask -TaskName test"
            files = {
                "a.ps1": b"",
                "b.ps1": b"\0\n" + bad,
                "c space.ps1": "# привет\n".encode() + bad,
                "d.ps1": bad,
                "ignored.md": bad,
            }
            for name, data in files.items():
                Path(root, name).write_bytes(data)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            Path(root, "d.ps1").write_bytes(b"")
            with patch.object(subprocess, "run", wraps=subprocess.run) as run:
                found = guard.scan_staged(root)
            self.assertEqual([(v.path, v.line) for v in found], [("c space.ps1", 2), ("d.ps1", 1)])
            calls = [c for c in run.call_args_list if c.args[0][1] in ("show", "cat-file")]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].kwargs["input"], b":a.ps1\0:b.ps1\0:c space.ps1\0:d.ps1\0")

    def test_invalid_batch_fails_closed(self):
        header = b"a" * 40 + b" blob 2\n"
        for output in (b"", b":x missing\n", header + b"x\n", header + b"xx!", header + b"xx\n!"):
            with self.subTest(output=output), patch.object(subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, output)
                with self.assertRaises(RuntimeError):
                    list(guard._staged_blobs(["x"], "."))
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"failure")
            with self.assertRaisesRegex(RuntimeError, "failure"):
                list(guard._staged_blobs(["x"], "."))
