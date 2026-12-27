"""Exercise the real binary transport against offline Python children."""
import subprocess
import sys
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import gitlab_client as client


class BinaryDownloadTests(unittest.TestCase):
    def download(self, source, limit, timeout=10):
        popen = subprocess.Popen
        children = []

        def spawn(argv, **kwargs):
            proc = popen([sys.executable, "-c", "import sys; " + source], **kwargs)
            # Exclude OS process startup and reaping latency from pipe timing.
            wait = proc.wait
            self.wait_seconds = 0

            def timed_wait(*args, **kwargs):
                start = time.perf_counter()
                try:
                    return wait(*args, **kwargs)
                finally:
                    self.wait_seconds += time.perf_counter() - start

            proc.wait = timed_wait
            self.spawned_at = time.perf_counter()
            children.append(proc)
            return proc

        with patch.object(client.shutil, "which", return_value="offline"), \
                patch.object(client, "_record_timing"), patch.object(subprocess, "Popen", spawn):
            try:
                return client.GitLabClient(timeout=timeout).get_binary("host", "/artifact", max_bytes=limit)
            finally:
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].returncode)
                self.assertTrue(children[0].stdout.closed)

    def test_exact_limit_and_empty(self):
        raw = bytes(range(256)) * 256 + b"\r\n"
        self.assertEqual(self.download("sys.stdout.buffer.write(bytes(range(256))*256+b'\\r\\n')", len(raw)), raw)
        self.assertEqual(self.download("pass", 0), b"")

    def test_one_over(self):
        with self.assertRaises(client.TGitlabError) as caught:
            self.download("sys.stdout.buffer.write(b'x'*65537)", 65536)
        self.assertEqual(caught.exception.code, "artifact_limit_exceeded")

    def test_large_output_has_bounded_peak(self):
        if tracemalloc.is_tracing():
            self.skipTest("requires isolated allocation tracing")
        tracemalloc.start()
        try:
            with self.assertRaises(client.TGitlabError) as caught:
                self.download("sys.stderr.buffer.write(b'y'*8000000); sys.stdout.buffer.write(b'x'*8000000)", 1024)
            self.assertEqual(caught.exception.code, "artifact_limit_exceeded")
            self.assertLess(tracemalloc.get_traced_memory()[1], 4000000)
        finally:
            tracemalloc.stop()

    def test_failure_precedes_limit_and_hides_output(self):
        with self.assertRaises(client.TGitlabError) as caught:
            self.download("print('secret'); sys.exit('secret')", 1)
        self.assertEqual(caught.exception.code, "artifact_download_failed")
        self.assertNotIn("secret", str(caught.exception))

    def test_timeout_reaps_child(self):
        with self.assertRaises(client.TGitlabError) as caught:
            self.download("import time; print('secret', flush=True); time.sleep(30)", 1, timeout=0.25)
        self.assertEqual(caught.exception.code, "gitlab_timeout")
        self.assertNotIn("secret", str(caught.exception))

    def test_inherited_stdout_deadline_after_exit_and_kill(self):
        for parent_sleep in (0, 10):
            with self.subTest(parent_sleep=parent_sleep):
                source = (
                    "import subprocess, time; "
                    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'], "
                    "stdout=sys.stdout); "
                    f"time.sleep({parent_sleep})"
                )
                with self.assertRaises(client.TGitlabError) as caught:
                    self.download(source, 1, timeout=0.8)
                self.assertEqual(caught.exception.code, "gitlab_timeout")
                self.assertLess(time.perf_counter() - self.spawned_at - self.wait_seconds, 2.5)
