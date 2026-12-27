"""Offline owned-process receipt and pipe lifetime contracts."""

import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "lenovo_worker"))
import job_lifecycle


def command(source):
    args = [sys.executable, "-c", source]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


class OutputTests(unittest.TestCase):
    def test_decoded_character_boundaries(self):
        raw = b"x" * 32767 + b"\r\n\xf0\x9f\x98\x80\xff\rZ\xe2"
        expected = "x" * 32767 + "\n😀�\nZ�"
        source = "import os; os.write(1,b'x'*32767+" + repr(raw[32767:]) + ")"
        for limit in (0, 32769, len(expected)-1, len(expected), len(expected)+1):
            with self.subTest(limit=limit):
                result = job_lifecycle.execute(command(source), os.getcwd(), 10, limit)
                self.assertEqual(result["stdout"], expected[:limit])
                self.assertEqual(result["stderr"], "")
                self.assertEqual(result["output_truncated"], len(expected) > limit)

    def test_both_pipes_drain_and_close_even_after_limit(self):
        source = ("import os; [(os.write(1,b'a'*65536),os.write(2,b'b'*65536)) "
                  "for _ in range(64)]")
        owned = job_lifecycle.OwnedProcess(command(source), os.getcwd())
        owned.output_limit = 17
        owned.start()
        try:
            self.assertEqual(owned.wait(10), ("a"*18, "b"*18, 0))
            owned.settle_tree()
        finally:
            if owned.process.poll() is None:
                owned.stop()
        self.assertTrue(owned.process.stdout.closed)
        self.assertTrue(owned.process.stderr.closed)
        self.assertFalse(any(reader.is_alive() for reader in owned._readers))

    def test_timeout_preserves_detail_and_partial_streams(self):
        source = ("import os,time; os.write(1,b'a'*100000); "
                  "os.write(2,b'b'*100000); time.sleep(20)")
        result = job_lifecycle.execute(command(source), os.getcwd(), 2, 64)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["output_truncated"])
        self.assertEqual(result["stdout"], "a"*64)
        self.assertEqual(result["stderr"], ("timed out on the worker after 2s\n"+"b"*64)[:64])
