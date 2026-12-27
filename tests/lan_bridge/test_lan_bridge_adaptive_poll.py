"""Fast unit tests for adaptive backoff and fixed --poll intervals in lan_bridge.fetch_result."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))

import lan_bridge as bridge  # noqa: E402


class AdaptivePollTests(unittest.TestCase):
    def test_fetch_result_adaptive_backoff_and_fixed_intervals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "queue"
            (queue / "results").mkdir(parents=True)
            key = b"k" * 32
            job_id = "a" * 32

            sleeps: list[float] = []
            now = [0.0]

            def fake_monotonic() -> float:
                return now[0]

            def fake_sleep(seconds: float) -> None:
                sleeps.append(seconds)
                now[0] += seconds

            with mock.patch.object(bridge.time, "monotonic", fake_monotonic), \
                 mock.patch.object(bridge.time, "sleep", fake_sleep):
                with self.assertRaises(bridge.FetchTimeout):
                    bridge.fetch_result(str(queue), key, job_id, timeout_seconds=10.0)
            self.assertGreaterEqual(len(sleeps), 5)
            self.assertEqual(sleeps[:5], [0.25, 0.5, 1.0, 2.0, 2.0])

            for flags, timeout, expected in (
                ([], 2, [0.25, 0.5, 1.0, 0.25]),
                (["--poll", "0.4"], 1.2, [0.4, 0.4, 0.4]),
                (["--poll", "2"], 5, [2, 2, 1]),
                (["--poll", "30"], 60, [30, 30]),
            ):
                with self.subTest(flags=flags):
                    args = bridge.build_parser().parse_args(
                        ["fetch", "--queue", str(queue), "--key-file", "k",
                         "--id", job_id, "--timeout", str(timeout), *flags]
                    )
                    sleeps.clear()
                    now[0] = 0.0
                    with mock.patch.object(bridge.time, "monotonic", fake_monotonic), \
                         mock.patch.object(bridge.time, "sleep", fake_sleep), \
                         mock.patch.object(bridge, "load_key", return_value=key), \
                         mock.patch.object(bridge, "read", wraps=bridge.read) as read, \
                         mock.patch.object(sys, "stderr"):
                        args.func(args)
                    self.assertEqual(read.call_count, len(expected) + 1)
                    self.assertEqual([round(s, 6) for s in sleeps], expected)


if __name__ == "__main__":
    unittest.main()
