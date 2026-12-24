from __future__ import annotations

import multiprocessing
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import routing_guard  # noqa: E402


def _worker_disable_b(
    state_dir: str,
    cmd_b: str,
    b_loaded: multiprocessing.synchronize.Event,
    a_enabled: multiprocessing.synchronize.Event,
) -> None:
    os.environ["T_ROUTING_STATE_DIR"] = state_dir
    orig_load = routing_guard._load_disabled_map

    def synced_load(state_path: Path) -> dict[str, float]:
        result = orig_load(state_path)
        b_loaded.set()
        a_enabled.wait(timeout=1.0)
        return result

    routing_guard._load_disabled_map = synced_load
    rc = routing_guard.main(
        ["disable", "--service", "gitlab", "--command", cmd_b, "--user-authorized"]
    )
    if rc != 0:
        raise SystemExit(rc)


def _worker_enable_a(state_dir: str, cmd_a: str) -> None:
    os.environ["T_ROUTING_STATE_DIR"] = state_dir
    rc = routing_guard.main(["enable", "--service", "gitlab", "--command", cmd_a])
    if rc != 0:
        raise SystemExit(rc)


class ConcurrentUpdatesTest(unittest.TestCase):
    def test_concurrent_disable_b_cannot_revive_revoked_a(self) -> None:
        cmd_a = "glab mr list"
        cmd_b = "glab ci status"
        ctx = multiprocessing.get_context("spawn")

        with tempfile.TemporaryDirectory() as tmpdir:
            prev_env = os.environ.get("T_ROUTING_STATE_DIR")
            os.environ["T_ROUTING_STATE_DIR"] = tmpdir
            try:
                rc = routing_guard.main(
                    [
                        "disable",
                        "--service",
                        "gitlab",
                        "--command",
                        cmd_a,
                        "--user-authorized",
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(routing_guard.is_disabled("gitlab", cmd_a))

                b_loaded = ctx.Event()
                a_enabled = ctx.Event()

                proc_b = ctx.Process(
                    target=_worker_disable_b,
                    args=(tmpdir, cmd_b, b_loaded, a_enabled),
                )
                proc_b.start()
                self.assertTrue(
                    b_loaded.wait(timeout=5.0),
                    "worker B did not reach _load_disabled_map in time",
                )

                proc_a = ctx.Process(
                    target=_worker_enable_a,
                    args=(tmpdir, cmd_a),
                )
                proc_a.start()
                proc_a.join(timeout=5.0)
                self.assertFalse(proc_a.is_alive(), "worker A timed out")
                self.assertEqual(proc_a.exitcode, 0)

                a_enabled.set()
                proc_b.join(timeout=5.0)
                self.assertFalse(proc_b.is_alive(), "worker B timed out")
                self.assertEqual(proc_b.exitcode, 0)

                self.assertFalse(
                    routing_guard.is_disabled("gitlab", cmd_a),
                    "concurrent disable B revived revoked A",
                )
                self.assertTrue(routing_guard.is_disabled("gitlab", cmd_b))
            finally:
                if prev_env is None:
                    os.environ.pop("T_ROUTING_STATE_DIR", None)
                else:
                    os.environ["T_ROUTING_STATE_DIR"] = prev_env


if __name__ == "__main__":
    unittest.main()
