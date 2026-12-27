"""Offline owned-process receipt and pipe lifetime contracts."""

import os
import shlex
import subprocess
import sys
import unittest
from unittest import mock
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

    def test_second_reader_start_failure_closes_both_pipes(self):
        owned = job_lifecycle.OwnedProcess(
            command("import time; time.sleep(20)"), os.getcwd())
        owned.start()
        original = job_lifecycle.threading.Thread.start

        def start(reader):
            if owned._readers:
                raise RuntimeError("injected second start failure")
            original(reader)

        with mock.patch.object(job_lifecycle.threading.Thread, "start", start):
            with self.assertRaises(job_lifecycle.TreeTerminationUnknown):
                owned.wait(5)
        self.assertEqual(len(owned._readers), 1)
        self.assertFalse(owned._readers[0].is_alive())
        self.assertTrue(owned.process.stdout.closed)
        self.assertTrue(owned.process.stderr.closed)
        self.assertIsNotNone(owned.process.poll())

    def test_short_write_visible_before_held_writer_closes(self):
        owned = job_lifecycle.OwnedProcess("unused", os.getcwd())
        owned.process = mock.Mock()
        writers = []
        for name in ("stdout", "stderr"):
            read_fd, write_fd = os.pipe()
            writers.append(write_fd)
            setattr(owned.process, name, os.fdopen(read_fd, encoding="utf-8"))
            os.write(write_fd, name.encode() + b"\r\n")
        try:
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                owned._collect(0.5, stopping=True)
            self.assertEqual(caught.exception.output, "stdout\n")
            self.assertEqual(caught.exception.stderr, "stderr\n")
        finally:
            for writer in writers:
                os.close(writer)
            owned._collect(5, stopping=True)
        self.assertFalse(any(reader.is_alive() for reader in owned._readers))
