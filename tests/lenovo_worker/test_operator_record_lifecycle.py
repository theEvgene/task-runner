"""Record lifecycle regressions; real filesystem, doubled OS process boundary."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
import operator_windows as ow
from operator_config import Refused


class RecordLifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "worker.pid"
        self.marker = self.root / "worker.starting"
        self.spec = {"marker": "worker.py", "command": [sys.executable, "worker.py"],
                     "binding": {"cwd": str(self.root)}}
        self.head = "a" * 40
        self.api = ow.Windows.__new__(ow.Windows)
        self.record = {"pid": 12345, "marker": self.spec["marker"],
                       "command": self.spec["command"], "binding": self.spec["binding"],
                       "operator": {"schema": ow.SCHEMA, "created": 123,
                                    "jobHandle": 456, "revision": self.head}}

    def write_record(self):
        self.path.write_text(json.dumps(self.record), encoding="utf-8")

    def start(self):
        return self.api.start(self.root, "worker", self.spec, self.root, self.head)

    def stop(self):
        return self.api.stop(self.root, "worker", self.spec)

    def test_spawn_failure_clears_only_own_marker_and_allows_retry(self):
        with patch.object(ow.subprocess, "Popen", side_effect=FileNotFoundError("missing")):
            with self.assertRaisesRegex(Refused, "role-spawn-failed"):
                self.start()
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.stop()["state"], "not-recorded")
        with patch.object(ow.subprocess, "Popen", side_effect=OSError("retry")) as spawn:
            with self.assertRaisesRegex(Refused, "role-spawn-failed"):
                self.start()
            spawn.assert_called_once()
        self.assertFalse(self.marker.exists())

    def test_log_open_failure_does_not_leave_incomplete_start(self):
        (self.root / "worker.log").mkdir()
        with patch.object(ow.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(Refused, "role-spawn-failed"):
                self.start()
            spawn.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_post_spawn_failure_retains_incomplete_start(self):
        child = Mock(pid=54321)
        child.poll.return_value = None
        @contextmanager
        def unavailable(pid):
            yield None
        with patch.object(ow.subprocess, "Popen", return_value=child), \
                patch.object(self.api, "process", side_effect=unavailable):
            with self.assertRaisesRegex(Refused, "spawn-unverified"):
                self.start()
        child.kill.assert_called_once()
        self.assertTrue(self.marker.exists())
        with self.assertRaisesRegex(Refused, "incomplete-start"):
            self.stop()

    def test_verified_stop_retires_record_before_reused_pid_lookup(self):
        self.write_record()
        @contextmanager
        def verified(*args):
            yield "running", self.record["pid"], 99, self.record
        with patch.object(self.api, "verified", side_effect=verified), \
                patch.object(self.api, "members", side_effect=[{12345, 12346}, set()]), \
                patch.object(ow.job_tree, "terminate_job", return_value=True) as kill:
            result = self.stop()
        kill.assert_called_once_with(99)
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["killedPids"], [12345, 12346])
        self.assertFalse(self.path.exists())
        self.assert_fresh_start_after_retirement()

    def assert_fresh_start_after_retirement(self):
        # Represent a recycled old PID as a forbidden lookup. Both repeated
        # stop and the actual start preflight must ignore the retired record.
        with patch.object(self.api, "process", side_effect=AssertionError("old PID consulted")):
            self.assertEqual(self.stop()["state"], "not-recorded")
            self.assertEqual(self.api.inspect(self.root, "worker", self.spec, self.head),
                             ("absent", None))
        new_pid = 54321
        child = Mock(pid=new_pid)

        @contextmanager
        def new_process(pid):
            self.assertEqual(pid, new_pid, "retired/recycled PID consulted")
            yield 101

        self.api.k = Mock()
        with patch.object(ow.subprocess, "Popen", return_value=child) as spawn, \
                patch.object(self.api, "process", side_effect=new_process), \
                patch.object(self.api, "safe_job"), \
                patch.object(self.api, "members", return_value={new_pid}), \
                patch.object(self.api, "duplicate", return_value=202), \
                patch.object(self.api, "created", return_value=456), \
                patch.object(self.api, "alive", return_value=True), \
                patch.object(ow.job_tree, "contain", return_value=303), \
                patch.object(ow.job_tree, "resume_process", return_value=True), \
                patch.object(ow.job_tree, "close_job"):
            self.assertEqual(self.start(), {"state": "started", "pid": new_pid})
        spawn.assert_called_once()
        replacement = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(replacement["pid"], new_pid)
        self.assertEqual(replacement["operator"]["created"], 456)
        self.assertFalse(self.marker.exists())

    def test_exited_managed_role_retires_record_before_reused_pid_lookup(self):
        self.write_record()
        @contextmanager
        def exited(pid):
            self.assertEqual(pid, self.record["pid"])
            yield None
        # Run the real verified/stop path: only native process observation
        # is doubled. Natural exit never dispatches a kill or queries a job.
        with patch.object(self.api, "process", side_effect=exited) as observe, \
                patch.object(self.api, "members") as members, \
                patch.object(ow.job_tree, "terminate_job") as kill:
            self.assertEqual(self.stop(), {"state": "already-stopped", "pid": 12345,
                                          "killedPids": []})
            observe.assert_called_once_with(12345)
            members.assert_not_called()
            kill.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assert_fresh_start_after_retirement()

    def test_exited_role_record_retirement_failure_is_partial(self):
        self.write_record()
        @contextmanager
        def exited(pid):
            yield None
        with patch.object(self.api, "process", side_effect=exited), \
                patch.object(ow.job_tree, "terminate_job") as kill, \
                patch.object(Path, "unlink", side_effect=PermissionError("private path")):
            result = self.stop()
        self.assertEqual(result, {"state": "partial", "pid": 12345, "killedPids": [],
                                 "reason": "role-record-retirement-unavailable",
                                 "terminationConfirmed": False})
        kill.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_exited_role_changed_record_is_not_retired(self):
        self.write_record()
        other = {**self.record, "pid": 99999}
        @contextmanager
        def exited(pid):
            self.path.write_text(json.dumps(other), encoding="utf-8")
            yield None
        with patch.object(self.api, "process", side_effect=exited), \
                patch.object(ow.job_tree, "terminate_job") as kill:
            result = self.stop()
        self.assertEqual(result, {"state": "partial", "pid": 12345, "killedPids": [],
                                 "reason": "role-record-changed",
                                 "terminationConfirmed": False})
        kill.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), other)

    def test_exited_unmanaged_or_mismatched_record_remains_refused(self):
        @contextmanager
        def exited(pid):
            yield None
        for record in ({k: v for k, v in self.record.items() if k != "operator"},
                       {**self.record, "binding": {"cwd": "other"}}):
            with self.subTest(record=record):
                self.path.write_text(json.dumps(record), encoding="utf-8")
                with patch.object(self.api, "process", side_effect=exited), \
                        patch.object(ow.job_tree, "terminate_job") as kill:
                    with self.assertRaisesRegex(Refused, "legacy-tree-unverified"):
                        self.stop()
                kill.assert_not_called()
                self.assertEqual(json.loads(self.path.read_text()), record)

    def test_unconfirmed_termination_keeps_record(self):
        self.write_record()
        @contextmanager
        def verified(*args):
            yield "running", self.record["pid"], 99, self.record
        with patch.object(self.api, "verified", side_effect=verified), \
                patch.object(self.api, "members", return_value={12345}), \
                patch.object(ow.job_tree, "terminate_job", return_value=False):
            with self.assertRaisesRegex(Refused, "job-termination-unverified"):
                self.stop()
        self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_changed_record_is_not_retired(self):
        self.write_record()
        other = {**self.record, "pid": 99999}
        @contextmanager
        def verified(*args):
            yield "running", self.record["pid"], 99, self.record
        def terminate(job):
            self.path.write_text(json.dumps(other), encoding="utf-8")
            return True
        with patch.object(self.api, "verified", side_effect=verified), \
                patch.object(self.api, "members", side_effect=[{12345}, set()]), \
                patch.object(ow.job_tree, "terminate_job", side_effect=terminate):
            result = self.stop()
        self.assertEqual(result, {"state": "partial", "pid": 12345,
                                 "killedPids": [12345], "reason": "role-record-changed",
                                 "terminationConfirmed": True})
        self.assertEqual(json.loads(self.path.read_text()), other)

    def test_record_retirement_io_failure_keeps_confirmed_evidence(self):
        self.write_record()
        @contextmanager
        def verified(*args):
            yield "running", self.record["pid"], 99, self.record
        for members in ({12345, 12346}, set()):
            with self.subTest(members=members):
                observed = [members, set()] if members else [set()]
                with patch.object(self.api, "verified", side_effect=verified), \
                        patch.object(self.api, "members", side_effect=observed), \
                        patch.object(ow.job_tree, "terminate_job", return_value=True) as kill, \
                        patch.object(Path, "unlink", side_effect=PermissionError("private path")):
                    result = self.stop()
                self.assertEqual(result, {"state": "partial", "pid": 12345,
                    "killedPids": sorted(members), "reason": "role-record-retirement-unavailable",
                    "terminationConfirmed": True})
                self.assertEqual(kill.call_count, int(bool(members)))
                self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_already_empty_verified_job_retires_record(self):
        self.write_record()
        @contextmanager
        def verified(*args):
            yield "running", self.record["pid"], 99, self.record
        with patch.object(self.api, "verified", side_effect=verified), \
                patch.object(self.api, "members", return_value=set()), \
                patch.object(ow.job_tree, "terminate_job") as kill:
            self.assertEqual(self.stop()["state"], "already-stopped")
            kill.assert_not_called()
        self.assertFalse(self.path.exists())


    @contextmanager
    def live_role(self):
        @contextmanager
        def process(pid):
            self.assertEqual(pid, self.record["pid"])
            yield 101
        def membership(handle, job, inside):
            inside._obj.value = 1
            return True
        self.api.k = Mock()
        self.api.k.IsProcessInJob.side_effect = membership
        with patch.object(self.api, "process", side_effect=process, create=True), \
                patch.object(self.api, "created", return_value=123, create=True), \
                patch.object(self.api, "image", return_value=Path(sys.executable), create=True), \
                patch.object(self.api, "argv", return_value=self.spec["command"], create=True), \
                patch.object(self.api, "alive", return_value=True, create=True), \
                patch.object(self.api, "duplicate", return_value=99, create=True), \
                patch.object(self.api, "safe_job", create=True), \
                patch.object(self.api, "members", create=True) as members:
            yield members

    def test_interrupted_resume_verified_stop_clears_marker_and_record(self):
        self.write_record()
        self.marker.touch()
        with self.live_role() as members, \
                patch.object(ow.job_tree, "terminate_job", return_value=True) as kill:
            members.side_effect = [{12345}, {12345}, {12345}, set()]
            # Even a complete record cannot prove a suspended role was resumed.
            with self.assertRaisesRegex(Refused, "incomplete-start"):
                self.api.inspect(self.root, "worker", self.spec, self.head)
            self.api.k.IsProcessInJob.assert_called_once()
            self.assertTrue(self.marker.exists())
            self.assertEqual(self.stop(), {"state": "stopped", "pid": 12345,
                                          "killedPids": [12345]})
            kill.assert_called_once_with(99)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.stop()["state"], "not-recorded")
        self.assertEqual(self.api.inspect(self.root, "worker", self.spec, self.head),
                         ("absent", None))

    def test_interrupted_start_without_live_verified_identity_refuses(self):
        self.marker.touch()
        with patch.object(ow.job_tree, "terminate_job") as kill:
            with self.assertRaisesRegex(Refused, "incomplete-start"):
                self.stop()
            self.write_record()
            @contextmanager
            def exited(pid):
                yield None
            with patch.object(self.api, "process", side_effect=exited, create=True):
                with self.assertRaisesRegex(Refused, "incomplete-start"):
                    self.stop()
            self.record["operator"]["created"] += 1
            self.write_record()
            with self.live_role():
                with self.assertRaisesRegex(Refused, "process-identity-mismatch"):
                    self.stop()
            kill.assert_not_called()
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_interrupted_start_cleanup_failure_preserves_record_and_evidence(self):
        self.write_record()
        self.marker.touch()
        with self.live_role() as members, \
                patch.object(ow.job_tree, "terminate_job", return_value=True), \
                patch.object(Path, "unlink", side_effect=PermissionError("marker busy")):
            members.side_effect = [{12345}, {12345}, set()]
            self.assertEqual(self.stop(), {"state": "partial", "pid": 12345,
                "killedPids": [12345], "reason": "role-record-retirement-unavailable",
                "terminationConfirmed": True})
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_interrupted_start_unconfirmed_termination_preserves_marker(self):
        self.write_record()
        self.marker.touch()
        with self.live_role() as members, \
                patch.object(ow.job_tree, "terminate_job", return_value=False):
            members.return_value = {12345}
            with self.assertRaisesRegex(Refused, "job-termination-unverified"):
                self.stop()
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads(self.path.read_text()), self.record)


if __name__ == "__main__":
    unittest.main()
