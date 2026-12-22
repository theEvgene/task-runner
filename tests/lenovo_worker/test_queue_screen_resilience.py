"""Fast regressions: bounded recent scan, distinct errors, timeout and progress."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))

import lan_bridge  # noqa: E402
import queue_screen as cli  # noqa: E402
import queue_status as screen  # noqa: E402

SECRET = "fixture-secret-resilience-7x"


def publish_job(queue: Path, key: bytes, job_id: str) -> str:
    payload = lan_bridge.build_job_payload(
        job_id=job_id, command=SECRET, working_directory=os.fspath(queue.parent))
    raw = lan_bridge.seal(payload, key)
    lan_bridge.publish(str(queue / "jobs"), job_id, raw)
    return hashlib.sha256(raw).hexdigest()


def publish_result(queue: Path, key: bytes, job_id: str, finished_at: str = "") -> None:
    payload = lan_bridge.build_result_payload(
        job_id, status="completed", exit_code=0, finished_at=finished_at)
    lan_bridge.publish(str(queue / "results"), job_id,
                       lan_bridge.seal(payload, key))


def publish_claim(queue: Path, key: bytes, job_id: str, digest: str) -> None:
    claim = {"schema": "lenovo-job-claim/1", "kind": "claim", "id": job_id,
             "owner": {"instance": "fixture-owner", "pid": os.getpid()},
             "generation": "ab" * 16, "claimed_at": "2026-11-22T00:00:00+00:00",
             "resources": [], "job_envelope_sha256": digest,
             "state": "owned-unknown-until-signed-result"}
    lan_bridge.publish(str(queue / "claims"), job_id, lan_bridge.seal(claim, key))


class QueueResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="screen-resilience-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.queue = self.root / "queue"
        for folder in ("jobs", "results"):
            (self.queue / folder).mkdir(parents=True)
        self.key = os.urandom(32)
        self.key_file = self.root / "key.bin"
        self.key_file.write_bytes(self.key)
        self.state = self.root / "state"
        self.state.mkdir()

    def invoke(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_large_queue_recent_scan_is_bounded_and_keeps_unresolved(self) -> None:
        base = 1795392000
        ids = []
        for number in range(1, 41):
            job_id = f"{number:032x}"
            publish_job(self.queue, self.key, job_id)
            finished = f"2026-11-22T00:{number // 60:02d}:{number % 60:02d}Z"
            publish_result(self.queue, self.key, job_id, finished)
            for folder in ("jobs", "results"):
                path = self.queue / folder / f"{job_id}.json"
                os.utime(path, (base + number, base + number))
            ids.append(job_id)
        pending = f"{41:032x}"
        publish_job(self.queue, self.key, pending)
        active = f"{42:032x}"
        digest = publish_job(self.queue, self.key, active)
        publish_claim(self.queue, self.key, active, digest)
        events = []
        with mock.patch.object(screen, "read_record",
                               wraps=screen.read_record) as read_record:
            snapshot = screen.build_snapshot(
                self.queue, self.key, self.state, recent_limit=2,
                progress=events.append)
        self.assertLessEqual(read_record.call_count, 10)
        self.assertEqual(snapshot["scan"]["mode"], "bounded-recent")
        self.assertEqual(snapshot["scan"]["candidates"], 42)
        self.assertEqual(snapshot["scan"]["skipped"], 38)
        self.assertEqual([entry["id"] for entry in snapshot["recent"]],
                         [ids[-1], ids[-2]])
        self.assertEqual([entry["id"] for entry in snapshot["active"]], [active])
        self.assertEqual([entry["id"] for entry in snapshot["pending"]], [pending])
        self.assertTrue({"listing", "selected", "scanning"}
                        <= {event["phase"] for event in events})
        self.assertIn("scan limited for speed", screen.render_text(snapshot))
        self.assertNotIn(SECRET, json.dumps(snapshot))

    def test_error_categories_are_distinct_and_path_free(self) -> None:
        code, _, err = self.invoke(
            ["--config", str(self.root / "missing.json"), "--once"])
        self.assertEqual(code, 2)
        self.assertIn("invalid configuration", err)
        self.assertNotIn("key unavailable", err)
        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        code, _, err = self.invoke(["--config", str(bad), "--once"])
        self.assertEqual(code, 2)
        self.assertIn("invalid configuration", err)
        for key_path in (self.root / "missing-key", self.root / "bad-key"):
            if key_path.name == "bad-key":
                key_path.write_bytes(b"short")
            code, _, err = self.invoke(["--queue", str(self.queue), "--key-file",
                                        str(key_path), "--once"])
            self.assertEqual(code, 2)
            self.assertIn("key unavailable or invalid", err)
            self.assertNotIn("invalid configuration", err)
            self.assertNotIn(str(key_path), err)
        missing_queue = self.root / "offline-share" / "queue"
        code, _, err = self.invoke(["--queue", str(missing_queue), "--key-file",
                                    str(self.key_file), "--once"])
        self.assertEqual(code, 2)
        self.assertIn("share unavailable", err)
        self.assertIn("SMB", err)
        self.assertNotIn("invalid configuration", err)
        self.assertNotIn("key unavailable", err)
        self.assertNotIn(str(missing_queue), err)

    def test_slow_scan_times_out_with_distinct_message(self) -> None:
        def slow(*_args, **_kwargs):
            time.sleep(0.4)
            return {}

        with mock.patch.object(screen, "build_snapshot", side_effect=slow):
            code, _, err = self.invoke(
                ["--queue", str(self.queue), "--key-file", str(self.key_file),
                 "--once", "--scan-timeout", "0.05"])
        self.assertEqual(code, 1)
        self.assertIn("screen timeout", err)
        self.assertIn("slow queue scan", err)
        self.assertNotIn("invalid configuration", err)
        self.assertNotIn(SECRET, err)

    def test_multi_queue_progress_and_single_progress(self) -> None:
        share = self.root / "share"
        share.mkdir()
        raw = {"schema": "lenovo-worker-queues/1",
               "sharedDir": str(share), "trashDir": str(self.root / "trash"),
               "smb": {"fixtureLocalDir": str(share)}, "queues": {}}
        for label in ("primary", "secondary"):
            queue = share / label
            for folder in ("jobs", "results"):
                (queue / folder).mkdir(parents=True)
            key_file = self.root / f"{label}.key"
            key_file.write_bytes(os.urandom(32))
            state = self.root / f"{label}-state"
            state.mkdir()
            raw["queues"][label] = {"queueDir": str(queue),
                                    "keyFile": str(key_file),
                                    "stateDir": str(state)}
            publish_job(queue, key_file.read_bytes(), f"{1:032x}")
        config = self.root / "config.json"
        config.write_text(json.dumps(raw), encoding="utf-8")
        code, out, err = self.invoke(["--config", str(config), "--once"])
        self.assertEqual(code, 0, err)
        self.assertIn("primary", out)
        self.assertIn("secondary", out)
        self.assertIn("Loading Queue Status", err)
        self.assertIn("primary", err)
        self.assertIn("secondary", err)
        self.assertIn("scanning", err)
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn(str(share), out + err)
        code, out, err = self.invoke(
            ["--queue", str(self.queue), "--key-file", str(self.key_file),
             "--once", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["schema"], screen.SNAPSHOT_SCHEMA)
        self.assertIn("Loading queue status", err)


if __name__ == "__main__":
    unittest.main()
