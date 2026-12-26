"""Fast unit tests for adaptive backoff and --poll cap in lan_bridge.fetch_result."""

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
    def test_fetch_result_adaptive_backoff_and_poll_cap(self) -> None:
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

            args = bridge.build_parser().parse_args(
                ["fetch", "--queue", str(queue), "--key-file", "k",
                 "--id", job_id, "--poll", "0.4"]
            )
            self.assertEqual(args.poll, 0.4)
            sleeps.clear()
            now[0] = 0.0
            with mock.patch.object(bridge.time, "monotonic", fake_monotonic), \
                 mock.patch.object(bridge.time, "sleep", fake_sleep):
                with self.assertRaises(bridge.FetchTimeout):
                    bridge.fetch_result(
                        str(queue), key, job_id,
                        timeout_seconds=2.0, poll_seconds=args.poll,
                    )
            self.assertGreaterEqual(len(sleeps), 3)
            self.assertEqual(sleeps[:3], [0.25, 0.4, 0.4])


if __name__ == "__main__":
    unittest.main()
