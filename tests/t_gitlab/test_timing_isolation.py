"""Offline CLI runners record timings without touching the caller's journal."""

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

if __package__:
    from . import auto_cli_fixtures, gitlab_fakes, test_slice_discussions_reply
else:
    import auto_cli_fixtures
    import gitlab_fakes
    import test_slice_discussions_reply

KEY = "T_OPERATION_TIMINGS_FILE"
RUNNERS = (
    (gitlab_fakes, gitlab_fakes.run_cli),
    (auto_cli_fixtures, auto_cli_fixtures._cli),
    (test_slice_discussions_reply, test_slice_discussions_reply._run_cli),
)


class TimingIsolationTests(unittest.TestCase):
    def test_records_locally_and_restores_outer_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, T_OPERATION_TIMINGS="1"):
            outer = Path(tmp) / "outer.jsonl"
            outer.write_bytes(b"sentinel")
            os.environ[KEY] = str(outer)
            argv = ["status", "--op-id", "offline-test", "--state-dir", tmp,
                    "--log-file", str(Path(tmp) / "log")]
            for module, run in RUNNERS:
                with self.subTest(module=module.__name__):
                    main = module.main
                    journals = []

                    def observe(*args, **kwargs):
                        journal = Path(os.environ[KEY])
                        self.assertNotEqual(journal, outer)
                        journals.append(journal)
                        result = main(*args, **kwargs)
                        event = json.loads(journal.read_text(encoding="utf-8"))
                        self.assertEqual(event["op_id"], "offline-test")
                        return result

                    with patch.object(module, "main", observe):
                        run(argv)
                    self.assertEqual(os.environ[KEY], str(outer))
                    self.assertEqual(outer.read_bytes(), b"sentinel")
                    self.assertFalse(journals[0].exists())

    def test_exception_restores_absent_setting(self):
        with patch.dict(os.environ):
            os.environ.pop(KEY, None)
            for module, run in RUNNERS:
                with self.subTest(module=module.__name__):
                    with patch.object(module, "main", side_effect=RuntimeError):
                        with self.assertRaises(RuntimeError):
                            run([])
                    self.assertNotIn(KEY, os.environ)

    def test_overlapping_runners_restore_after_nested_failure(self):
        started, entered = Event(), Event()
        paths = []

        def nested(*args, **kwargs):
            paths.append(os.environ[KEY])
            raise RuntimeError("nested failure")

        def first(*args, **kwargs):
            paths.append(os.environ[KEY])
            self.assertTrue(started.wait(5))
            self.assertFalse(entered.wait(0.1))
            self.assertEqual(os.environ[KEY], paths[0])
            auto_cli_fixtures._cli([])

        def second(*args, **kwargs):
            entered.set()
            paths.append(os.environ[KEY])
            print("{}")
            return 0

        def compete():
            started.set()
            return test_slice_discussions_reply._run_cli([])

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            outer = Path(tmp) / "outer.jsonl"
            os.environ[KEY] = str(outer)
            with (patch.object(gitlab_fakes, "main", first),
                  patch.object(auto_cli_fixtures, "main", nested),
                  patch.object(test_slice_discussions_reply, "main", second),
                  ThreadPoolExecutor(max_workers=1) as pool):
                with gitlab_fakes.isolated_timings():
                    enclosing = os.environ[KEY]
                    future = pool.submit(compete)
                    with self.assertRaisesRegex(RuntimeError, "nested failure"):
                        gitlab_fakes.run_cli([])
                    self.assertEqual(os.environ[KEY], enclosing)
                self.assertEqual(future.result(timeout=5), (0, {}))
            self.assertEqual(os.environ[KEY], str(outer))
            self.assertEqual(len(set(paths + [enclosing, str(outer)])), 5)
            self.assertFalse(outer.exists())
