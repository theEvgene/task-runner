"""Local queue/worker screen fixtures (issue #169, stdlib only).

Covers the read-only snapshot on temp dirs plus an ephemeral key: pending,
active, finished, refused and connection-lost states; owner-liveness honesty;
privacy; and pid identity (healthy, legacy, mismatch, corrupt). No live Lenovo
run: pids are fixture values or this host's own test subprocesses.
"""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))

import lan_bridge  # noqa: E402
import queue_screen  # noqa: E402
import queue_status as screen  # noqa: E402
import wait  # noqa: E402

SCREEN_CLI = ROOT / "scripts/lenovo_worker/queue_screen.py"
SECRET_COMMAND = "fixture-secret-command-proof-9z"


def seal_job(queue: Path, key: bytes, command: str = "echo hi") -> str:
    # Only signed-queue inputs are needed; never import the launcher fixture,
    # whose worker/cleaner/launch paths would introduce unrelated test edges.
    job_id = os.urandom(16).hex()
    payload = lan_bridge.build_job_payload(
        job_id=job_id, command=command, working_directory=os.fspath(queue.parent))
    lan_bridge.publish(str(queue / "jobs"), job_id, lan_bridge.seal(payload, key))
    return job_id


def job_digest(queue: Path, job_id: str) -> str:
    return hashlib.sha256(
        (queue / "jobs" / f"{job_id}.json").read_bytes()).hexdigest()


def publish_claim(queue: Path, key: bytes, job_id: str, pid: int,
                  generation: str = "ab" * 16) -> dict:
    claim = {"schema": "lenovo-job-claim/1", "kind": "claim", "id": job_id,
             "owner": {"instance": "fixture-owner", "pid": pid},
             "generation": generation, "claimed_at": "2026-11-22T00:00:00+00:00",
             "resources": [], "job_envelope_sha256": job_digest(queue, job_id),
             "state": "owned-unknown-until-signed-result"}
    lan_bridge.publish(str(queue / "claims"), job_id,
                       lan_bridge.seal(claim, key))
    return claim


def publish_start(queue: Path, key: bytes, job_id: str, claim: dict,
                  child_pid: int = 424242, **overrides) -> dict:
    record = {"schema": "lenovo-job-start/1", "kind": "start", "id": job_id,
              "owner": dict(claim["owner"]), "generation": claim["generation"],
              "child_pid": child_pid, "started_at": "2026-11-22T00:00:00+00:00",
              "resources": [], "job_envelope_sha256": claim["job_envelope_sha256"]}
    record.update(overrides)
    lan_bridge.publish(str(queue / "starts"), job_id,
                       lan_bridge.seal(record, key))
    return record


def publish_result(queue: Path, key: bytes, job_id: str, **fields) -> None:
    payload = lan_bridge.build_result_payload(job_id, **fields)
    lan_bridge.publish(str(queue / "results"), job_id,
                       lan_bridge.seal(payload, key))


class QueueScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="lenovo-screen-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key_file = self.root / "key.bin"
        self.key = os.urandom(32)
        self.key_file.write_bytes(self.key)
        self.queue = self.root / "queue"
        (self.queue / "jobs").mkdir(parents=True)
        (self.queue / "results").mkdir()
        self.state = self.root / "state"
        self.state.mkdir()

    def snapshot(self, **kwargs) -> dict:
        return screen.build_snapshot(self.queue, self.key, self.state, **kwargs)

    def assert_private(self, snapshot: dict, text: str) -> None:
        blob = json.dumps(snapshot) + text
        self.assertNotIn(SECRET_COMMAND, blob)
        self.assertNotIn(self.key.hex(), blob)
        self.assertNotIn("fixture-secret", blob)
        self.assertNotIn("running", text.lower())

    def live(self, *args: str) -> subprocess.Popen:
        """A live process whose command line carries a provable marker."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", *args],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop, proc)
        return proc

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        try:
            proc.terminate()
            proc.wait(10)
        except OSError:
            pass

    def write_pid(self, role: str, **record) -> None:
        (self.state / f"{role}.pid").write_text(
            json.dumps(record), encoding="utf-8")

    def modern(self, pid: int, marker: str = "worker.py",
               command: list | None = None, **binding) -> dict:
        return {"pid": pid, "marker": marker, "started": "t",
                "command": command or ["fixture-role"], "binding": binding}

    def test_pending_job_is_unknown_not_healthy(self) -> None:
        job_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["connection"]["state"], "ok")
        self.assertEqual(snapshot["counts"]["unknown"], 1)
        self.assertEqual(snapshot["counts"]["active"], 0)
        entry = snapshot["pending"][0]
        self.assertEqual((entry["id"], entry["outcome"]), (job_id, "unknown"))
        self.assertFalse(entry["confirmed"])
        text = screen.render_text(snapshot)
        self.assertIn(job_id, text)
        self.assert_private(snapshot, text)

    def test_active_job_is_waiting_with_unconfirmed_start(self) -> None:
        job_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        publish_claim(self.queue, self.key, job_id, pid=os.getpid())
        snapshot = self.snapshot()
        self.assertEqual(snapshot["counts"]["active"], 1)
        entry = snapshot["active"][0]
        self.assertEqual(entry["outcome"], "waiting")
        self.assertFalse(entry["confirmed"])
        self.assertFalse(entry["startConfirmed"])
        self.assertTrue(entry["ownerAlive"])
        self.assertIn("ownership, not liveness", entry["detail"])
        text = screen.render_text(snapshot)
        self.assertIn("UNCONFIRMED", text)
        self.assert_private(snapshot, text)

    def test_two_active_jobs_with_confirmed_starts(self) -> None:
        ids = [seal_job(self.queue, self.key, command=SECRET_COMMAND)
               for _ in range(2)]
        for job_id in ids:
            claim = publish_claim(self.queue, self.key, job_id,
                                  pid=os.getpid())
            publish_start(self.queue, self.key, job_id, claim)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["counts"]["active"], 2)
        self.assertEqual(sorted(e["id"] for e in snapshot["active"]), sorted(ids))
        self.assertTrue(all(e["startConfirmed"] for e in snapshot["active"]))
        text = screen.render_text(snapshot)
        for job_id in ids:
            self.assertIn(job_id, text)
        self.assert_private(snapshot, text)

    def test_signed_start_must_bind_the_same_job_and_claim(self) -> None:
        for overrides in ({"schema": "wrong-start-schema"},
                          {"job_envelope_sha256": "0" * 64},
                          {"resources": ["different-resource"]}):
            with self.subTest(overrides=overrides):
                job_id = seal_job(self.queue, self.key)
                claim = publish_claim(self.queue, self.key, job_id, pid=os.getpid())
                publish_start(self.queue, self.key, job_id, claim, **overrides)
                snapshot = self.snapshot()
                entry = next(item for item in snapshot["active"] if item["id"] == job_id)
                self.assertEqual(entry["outcome"], "waiting")
                self.assertFalse(entry["startConfirmed"])
                self.assertFalse(entry["confirmed"])

    def test_dead_owner_stays_unknown_never_success(self) -> None:
        job_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        publish_claim(self.queue, self.key, job_id, pid=999999999)
        entry = self.snapshot()["active"][0]
        self.assertEqual(entry["outcome"], "waiting")
        self.assertFalse(entry["ownerAlive"])
        self.assertIn("outcome still unknown", entry["detail"])

    def test_finished_outcomes_verified_only(self) -> None:
        ok_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        publish_result(self.queue, self.key, ok_id, status="completed",
                       exit_code=0)
        fail_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        publish_result(self.queue, self.key, fail_id, status="completed",
                       exit_code=1)
        timeout_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        publish_result(self.queue, self.key, timeout_id, status="error",
                       exit_code=124, timed_out=True)
        snapshot = self.snapshot()
        by_id = {entry["id"]: entry for entry in snapshot["recent"]}
        self.assertEqual(by_id[ok_id]["outcome"], "success")
        self.assertEqual(by_id[fail_id]["outcome"], "worker_failure")
        self.assertEqual(by_id[timeout_id]["outcome"], "worker_timeout")
        self.assertTrue(all(entry["confirmed"] for entry in by_id.values()))
        text = screen.render_text(snapshot)
        self.assert_private(snapshot, text)

    def test_display_reuses_observer_classification_and_deadline(self) -> None:
        for fields in ({"status": "ok", "exit_code": 0},
                       {"status": "completed", "exit_code": 1},
                       {"status": "ok", "exit_code": False},
                       {"status": "error", "exit_code": 0},
                       {"status": "ok", "output_truncated": True},
                       {"status": "error", "timed_out": True,
                        "output_truncated": True}):
            with self.subTest(result=fields):
                info = wait.classify_result(fields)
                with mock.patch.object(wait, "classify_result",
                                       wraps=wait.classify_result) as classify:
                    self.assertEqual(screen._result_terminal(fields), {
                        "outcome": info["outcome"], "status": info["status"],
                        "exitCode": info["exit_code"],
                        "timedOut": info["timed_out"],
                        "truncated": info["output_truncated"]})
                    classify.assert_called_once_with(fields)
        for job in (None, {}, {"timeout_seconds": True},
                    {"timeout_seconds": 0}, {"timeout_seconds": 1},
                    {"timeout_seconds": 600}, {"timeout_seconds": 601},
                    {"timeout_seconds": 3600}, {"timeout_seconds": 3601},
                    {"timeout_seconds": 1.5}):
            with self.subTest(job=job):
                deadline = wait._signed_deadline(job)
                with mock.patch.object(wait, "_signed_deadline",
                                       wraps=wait._signed_deadline) as compute:
                    self.assertEqual(screen._deadline_s(job),
                                     deadline["seconds"] if deadline else None)
                    compute.assert_called_once_with(job)

    def test_unverifiable_result_is_refused_not_finished(self) -> None:
        job_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        (self.queue / "results" / f"{job_id}.json").write_bytes(
            b"not-a-signed-envelope")
        snapshot = self.snapshot()
        refused = snapshot["refused"]
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["id"], job_id)
        self.assertEqual(refused[0]["outcome"], "refused")
        self.assertFalse(refused[0]["confirmed"])
        self.assertEqual(snapshot["recent"], [])
        self.assertEqual(snapshot["counts"]["finished"], 0)
        self.assertEqual(snapshot["counts"]["refused"], 1)
        self.assertIn(job_id, screen.render_text(snapshot))

    def test_counts_are_disjoint_and_refused_visible_beyond_recent_limit(self) -> None:
        active = seal_job(self.queue, self.key)
        publish_claim(self.queue, self.key, active, pid=os.getpid())
        pending = seal_job(self.queue, self.key)
        finished = seal_job(self.queue, self.key)
        publish_result(self.queue, self.key, finished, status="ok", exit_code=0)
        orphan = "f" * 32
        publish_result(self.queue, self.key, orphan, status="ok", exit_code=0)
        bad_result = seal_job(self.queue, self.key)
        (self.queue / "results" / f"{bad_result}.json").write_bytes(b"corrupt")
        bad_request = "e" * 32
        (self.queue / "jobs" / f"{bad_request}.json").write_bytes(b"corrupt")
        for limit in (0, 1, 10):
            with self.subTest(recent_limit=limit):
                snapshot = self.snapshot(recent_limit=limit)
                self.assertEqual(snapshot["counts"], {"active": 1, "pending": 1,
                    "finished": 2, "refused": 2, "unknown": 1})
                self.assertEqual([entry["id"] for entry in snapshot["active"]], [active])
                self.assertEqual([entry["id"] for entry in snapshot["pending"]], [pending])
                self.assertEqual({entry["id"] for entry in snapshot["refused"]},
                                 {bad_result, bad_request})
                self.assertEqual(len(snapshot["recent"]), min(2, limit))
                self.assertTrue(all(entry["confirmed"] for entry in snapshot["recent"]))
                text = screen.render_text(snapshot)
                self.assertIn("Active: 1 | Pending/unknown: 1 | Finished results: 2 | Refused: 2", text)
                for job_id in (bad_result, bad_request):
                    self.assertEqual(text.count(job_id), 1)

    def test_missing_queue_is_connection_lost(self) -> None:
        gone = self.root / "no-queue"
        snapshot = screen.build_snapshot(gone, self.key, self.state)
        self.assertEqual(snapshot["connection"]["state"], "lost")
        self.assertEqual(snapshot["counts"]["active"], 0)
        text = screen.render_text(snapshot)
        self.assertIn("LOST", text)
        self.assertIn("nothing below is health evidence", text)

    def test_stale_worker_pid_is_stopped_not_up(self) -> None:
        self.write_pid("worker", **self.modern(
            999999999, command=["fixture-role"], queue=str(self.queue)))
        snapshot = self.snapshot()
        self.assertEqual(snapshot["worker"]["state"], "stopped")
        self.assertIn("stale record", snapshot["worker"]["detail"])

    def test_healthy_worker_and_cleaner_are_up(self) -> None:
        worker = self.live("worker.py")
        cleaner = self.live("cleaner.py")
        self.write_pid("worker", **self.modern(worker.pid,
                                               queue=str(self.queue)))
        self.write_pid("cleaner", **self.modern(cleaner.pid,
                                                marker="cleaner.py",
                                                command=["fixture-cleaner"]))
        snapshot = self.snapshot()
        self.assertEqual(snapshot["worker"]["state"], "up")
        self.assertEqual(snapshot["worker"]["pid"], worker.pid)
        self.assertEqual(snapshot["cleaner"]["state"], "up")
        text = screen.render_text(snapshot)
        self.assertIn("Worker: up", text)

    def test_legacy_live_record_is_unknown_not_up(self) -> None:
        worker = self.live("worker.py")
        self.write_pid("worker", pid=worker.pid, marker="worker.py",
                       started="t")
        info = self.snapshot()["worker"]
        self.assertEqual(info["state"], "unknown")
        self.assertIn("unrecognized pid format", info["detail"])

    def test_identity_mismatch_on_live_record_is_unknown_not_up(self) -> None:
        worker = self.live("worker.py")
        cases = (
            {"marker": "foreign-worker.py",
             "binding": {"queue": str(self.queue)}},
            {"marker": "worker.py",
             "binding": {"queue": str(self.root / "other-queue")}},
            {"marker": "worker.py",
             "binding": {"queue": str(self.queue),
                         "key_file": str(self.root / "other-key")}},
        )
        specs = {"worker": {
            "marker": "worker.py",
            "binding_subset": {"queue": str(self.queue),
                               "key_file": str(self.key_file)}},
            "cleaner": {"marker": "cleaner.py"}}
        for case in cases:
            with self.subTest(case=case):
                self.write_pid("worker", **self.modern(
                    worker.pid, marker=case["marker"], **case["binding"]))
                info = self.snapshot(role_specs=specs)["worker"]
                self.assertEqual(info["state"], "unknown")
                self.assertIn("config changed", info["detail"])

    def test_bool_pid_is_unknown_not_up(self) -> None:
        self.write_pid("worker", pid=True, marker="worker.py", started="t",
                       command=["fixture-role"], binding={})
        info = self.snapshot()["worker"]
        self.assertEqual(info["state"], "unknown")
        self.assertIn("corrupt pid file", info["detail"])

    def test_config_markers_resolve_roles_and_bad_config_refuses(self) -> None:
        worker = self.live("custom-worker-proof")
        cleaner = self.live("custom-cleaner-proof")
        config = {
            "queueDir": str(self.queue), "keyFile": str(self.key_file),
            "keyFormat": "raw", "stateDir": str(self.state),
            "workerMarker": "custom-worker-proof",
            "cleanerMarker": "custom-cleaner-proof",
            "workerCommand": [SECRET_COMMAND],
            "cleanerCommand": [SECRET_COMMAND],
        }
        self.write_pid("worker", **self.modern(
            worker.pid, marker="custom-worker-proof",
            command=[SECRET_COMMAND], queue=str(self.queue),
            key_file=str(self.key_file), cwd=""))
        self.write_pid("cleaner", **self.modern(
            cleaner.pid, marker="custom-cleaner-proof",
            command=[SECRET_COMMAND], cwd=""))
        cfg = self.root / "screen.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")

        def run_config() -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, os.fspath(SCREEN_CLI), "--config",
                 os.fspath(cfg), "--once", "--json"],
                capture_output=True, text=True, timeout=60, check=False)

        good = run_config()
        self.assertEqual(good.returncode, 0, good.stderr)
        snapshot = json.loads(good.stdout)
        self.assertEqual(snapshot["schema"], screen.SNAPSHOT_SCHEMA)
        self.assertEqual(snapshot["worker"]["state"], "up")
        self.assertEqual(snapshot["cleaner"]["state"], "up")
        self.assertNotIn(SECRET_COMMAND, good.stdout + good.stderr)
        self.assertNotIn(self.key.hex(), good.stdout + good.stderr)
        self.write_pid("worker", **self.modern(
            worker.pid, marker="other-worker-proof",
            command=[SECRET_COMMAND], queue=str(self.queue),
            key_file=str(self.key_file), cwd=""))
        mismatch = run_config()
        self.assertEqual(mismatch.returncode, 0, mismatch.stderr)
        self.assertEqual(json.loads(mismatch.stdout)["worker"]["state"],
                         "unknown")
        missing = subprocess.run(
            [sys.executable, os.fspath(SCREEN_CLI), "--config",
             os.fspath(self.root / "missing.json"), "--once"],
            capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(missing.returncode, 2)
        cfg.write_text("{not json", encoding="utf-8")
        self.assertEqual(run_config().returncode, 2)

    def test_unexpected_screen_error_exits_one(self) -> None:
        stderr = io.StringIO()
        boom = mock.patch.object(queue_screen, "show_once",
                                 side_effect=RuntimeError(SECRET_COMMAND))
        with boom, contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(io.StringIO()):
            code = queue_screen.main(
                ["--queue", os.fspath(self.queue), "--key-file",
                 os.fspath(self.key_file), "--once"])
        self.assertEqual(code, 1)
        self.assertIn("screen error: unexpected observation failure", stderr.getvalue())
        self.assertNotIn(SECRET_COMMAND, stderr.getvalue())
        self.assertNotIn("screen lost the queue", stderr.getvalue())

    def test_cli_once_prints_screen_and_bad_key_refuses(self) -> None:
        job_id = seal_job(self.queue, self.key, command=SECRET_COMMAND)
        run = subprocess.run(
            [sys.executable, os.fspath(SCREEN_CLI), "--queue",
             os.fspath(self.queue), "--key-file", os.fspath(self.key_file),
             "--once"], capture_output=True, text=True, timeout=60,
            check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(job_id, run.stdout)
        self.assertNotIn(SECRET_COMMAND, run.stdout)
        bad = self.root / "bad.bin"
        bad.write_bytes(b"short")
        refused = subprocess.run(
            [sys.executable, os.fspath(SCREEN_CLI), "--queue",
             os.fspath(self.queue), "--key-file", os.fspath(bad),
             "--once"], capture_output=True, text=True, timeout=60,
            check=False)
        self.assertEqual(refused.returncode, 2)


if __name__ == "__main__":
    unittest.main()
