"""Runtime regression tests for auto-merge review findings."""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_auto_engine import URL1  # noqa: E402
from t_gitlab import auto_runtime  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED  # noqa: E402


class RuntimeFindingTests(unittest.TestCase):
    def test_exclude_acquires_manual_mr_lock_or_blocks(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "auto.sqlite3"
        params = {"store_path": str(db), "host": "gitlab.example", "project": "group/app",
                  "target_branch": "main", "mode": "lenovo", "url": URL1}
        calls = []

        @contextmanager
        def blocked(url, manual=False):
            calls.append((url, manual))
            yield False

        with mock.patch.object(auto_runtime, "mr_lock", blocked):
            payload, code = auto_runtime.control("exclude", params)
        self.assertEqual((code, payload["ok"], payload["error"]["code"]),
                         (EXIT_BLOCKED, False, "mr_lock_unavailable"))
        self.assertEqual(calls, [(URL1, True)])
        self.assertIsNot(Store(db).get(URL1).get("excluded"), True)

        @contextmanager
        def granted(url, manual=False):
            calls.append((url, manual))
            yield True

        with mock.patch.object(auto_runtime, "mr_lock", granted):
            payload, code = auto_runtime.control("exclude", params)
        self.assertEqual(code, 0)
        self.assertTrue(payload["excluded"])
        self.assertTrue(Store(db).get(URL1)["excluded"])
        self.assertEqual(calls[-1], (URL1, True))


if __name__ == "__main__":
    unittest.main()
