"""Binary batch protocol and full linear walk contracts."""

import hashlib
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git import stack_git as sg

BASE = "a" * 40


def frame(parents, message=b"message\n"):
    identity = b" A <a@example.org> 1000000000 +0000\n"
    raw = (b"tree " + b"b" * 40 + b"\n" +
           b"".join(b"parent " + p.encode() + b"\n" for p in parents) +
           b"author" + identity + b"committer" + identity + b"\n" + message)
    size = str(len(raw)).encode()
    oid = hashlib.sha1(b"commit " + size + b"\0" + raw).hexdigest()
    return oid, oid.encode() + b" commit " + size + b"\n" + raw + b"\n"


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.git = sg.Git(Path.cwd())

    def walk(self, tip, data):
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(data))
        return self.git._walk(proc, BASE, tip)

    def test_limit_and_order(self):
        ids, frames = [BASE], []
        for _ in range(257):
            oid, data = frame([ids[-1]])
            ids.append(oid)
            frames.insert(0, data)
        self.assertEqual(self.walk(ids[-2], b"".join(frames[1:])), ids[1:-1])
        with self.assertRaises(sg.TGitError) as error:
            self.walk(ids[-1], b"".join(frames))
        self.assertEqual(error.exception.code, "stack-range-limit")

    def test_validation(self):
        for parents in ([], [BASE, "c" * 40]):
            with self.assertRaises(sg.TGitError) as error:
                self.walk(*frame(parents))
            self.assertEqual(error.exception.code, "stack-nonlinear-range")
        oid, data = frame([BASE])
        for bad, code in [(data.replace(b"message", b"changed"), "stack-object-mismatch"),
                          (oid.encode() + b" commit 8388609\n", "stack-output-limit")]:
            with self.assertRaises(sg.TGitError) as error:
                self.walk(oid, bad)
            self.assertEqual(error.exception.code, code)
        with self.assertRaises(sg.TGitError) as error:
            self.walk(*frame([BASE], b"\xff"))
        self.assertEqual(error.exception.code, "stack-message-encoding")

    def test_bad_frames(self):
        oid, data = frame([BASE])
        for bad in [oid.encode() + b" missing\n", data.replace(b"commit", b"blob"),
                    BASE.encode() + data[40:], data[:45], data[:-2], data[:-1] + b"!"]:
            with self.subTest(header=bad[:50]), self.assertRaises(sg.TGitError) as error:
                self.walk(oid, bad)
            self.assertEqual(error.exception.code, "stack-git-refused")

    def test_process_lifecycle(self):
        parent, first = frame([BASE])
        head, second = frame([parent])
        script = ("import sys,time; r=sys.stdin.buffer; w=sys.stdout.buffer; "
                  f"r.readline(); w.write({second!r}); w.flush(); "
                  f"r.readline(); w.write({first!r}); w.flush(); ")
        launch = subprocess.Popen
        children = []

        def start(*args, **kwargs):
            children.append(launch(*args, **kwargs))
            return children[-1]

        with patch.object(subprocess, "Popen", side_effect=start):
            self.assertEqual(self.git.linear(BASE, BASE), [])
            self.assertFalse(children)
            for ending, code in [("", None), ("sys.exit(7)", "stack-git-refused"),
                                 ("time.sleep(30)", "stack-git-unavailable")]:
                argv = [sys.executable, "-c", script + ending]
                with patch.object(self.git, "_command", return_value=(argv, os.environ)), \
                     patch.object(sg, "BATCH_TIMEOUT", 1 if "sleep" in ending else 60):
                    if code:
                        with self.assertRaises(sg.TGitError) as error:
                            self.git.linear(BASE, head)
                        self.assertEqual(error.exception.code, code)
                    else:
                        self.assertEqual(self.git.linear(BASE, head), [parent, head])
                self.assertIsNotNone(children[-1].returncode)
                self.assertTrue(children[-1].stdout.closed)
                self.assertTrue(children[-1].stdin.closed)
            self.assertEqual(len(children), 3)
