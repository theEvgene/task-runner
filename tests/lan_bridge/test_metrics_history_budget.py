"""Offline regression for metrics against an unbounded queue history (stdlib only).

The queue has 100000 synthetic completed jobs in ``jobs/``, ``claims/`` and
``results/``.  Entries are generated lazily so the fixture itself never creates
or materialises the full history.  The regression instruments every visited
entry across all three directories and requires both bounded work and an
explicit unknown result when the observation budget is exhausted.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "scripts" / "lan_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import queue_metrics as metrics  # noqa: E402

HISTORY_SIZE = 100_000
# The implementation may probe one extra entry to detect exhaustion.
MAX_VISITS = 10_001
EXPECTED_KEYS = {
    "queue_depth",
    "active_job_age_sec",
    "pending_count",
    "active_count",
    "retained_count",
    "measured_at",
}
FOLDERS = ("jobs", "claims", "results")


def make_id(n: int) -> str:
    return f"{n:032x}"


def is_history_file(name: str) -> bool:
    if len(name) != 37 or not name.endswith(".json"):
        return False
    stem = name[:-5]
    if len(stem) != 32 or any(ch not in "0123456789abcdef" for ch in stem):
        return False
    return 1 <= int(stem, 16) <= HISTORY_SIZE


class SyntheticEntry:
    """Minimal lazy DirEntry double for a completed history item."""

    __slots__ = ("name", "path", "_mtime")

    def __init__(self, name: str, path: str, mtime: float) -> None:
        self.name = name
        self.path = path
        self._mtime = mtime

    def is_file(self) -> bool:
        return True

    def is_dir(self) -> bool:
        return False

    def stat(self):
        mtime = self._mtime

        class Stat:
            st_mtime = mtime

        return Stat()


class LazyScandir:
    """Context-managed lazy iterator matching os.scandir's common surface."""

    def __init__(self, entries) -> None:
        self._entries = iter(entries)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._entries)

    def close(self) -> None:
        pass


class MetricsHistoryBudgetRegression(unittest.TestCase):
    def test_100000_history_entries_are_bounded_and_exhaustion_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="queue-metrics-budget-") as tmp:
            queue = Path(tmp) / "queue"
            for folder in FOLDERS:
                (queue / folder).mkdir(parents=True)

            visits = {folder: 0 for folder in FOLDERS}
            base_mtime = time.time() - 10_000
            folder_paths = {
                folder: os.path.normcase(os.path.abspath(os.fspath(queue / folder)))
                for folder in FOLDERS
            }
            original_scandir = os.scandir
            original_is_file = metrics.Path.is_file

            def lazy_entries(folder: str):
                directory = os.fspath(queue / folder)
                for index in range(1, HISTORY_SIZE + 1):
                    visits[folder] += 1
                    yield SyntheticEntry(
                        f"{make_id(index)}.json",
                        os.path.join(directory, f"{make_id(index)}.json"),
                        base_mtime - index,
                    )

            def synthetic_scandir(path):
                key = os.path.normcase(os.path.abspath(os.fspath(path)))
                for folder, expected in folder_paths.items():
                    if key == expected:
                        return LazyScandir(lazy_entries(folder))
                return original_scandir(path)

            def synthetic_is_file(path):
                normalized = os.path.normcase(os.path.abspath(os.fspath(path)))
                if normalized.startswith(folder_paths["results"] + os.sep):
                    visits["results"] += 1
                    return is_history_file(path.name)
                return original_is_file(path)

            with (
                mock.patch.object(metrics.os, "scandir", side_effect=synthetic_scandir),
                mock.patch.object(metrics.Path, "is_file", synthetic_is_file),
            ):
                result = metrics.queue_metrics(queue)

            total_visits = sum(visits.values())
            self.assertLessEqual(
                total_visits,
                MAX_VISITS,
                "metrics walked unbounded history: "
                f"{total_visits} entries visited {visits} for {HISTORY_SIZE} jobs",
            )
            self.assertEqual(set(result), EXPECTED_KEYS, result)
            measured = datetime.fromisoformat(result["measured_at"])
            self.assertIsNotNone(measured.tzinfo)
            self.assertEqual(measured.utcoffset(), timezone.utc.utcoffset(measured))
            self.assertEqual(
                {key: result[key] for key in EXPECTED_KEYS - {"measured_at"}},
                {key: None for key in EXPECTED_KEYS - {"measured_at"}},
                f"budget exhaustion must report explicit unknown after {visits}",
            )


if __name__ == "__main__":
    unittest.main()
