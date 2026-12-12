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
        self.api.k = Mock()
        self.api.k.ResumeThread.return_value = 1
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

    @contextmanager
    def spawn_boundary(self, **kwargs):
        with patch.object(ow.spawn, "create_job", return_value=303), \
                patch.object(ow.spawn, "spawn", **kwargs) as create, \
                patch.object(ow.job_tree, "terminate_job", return_value=True), \
                patch.object(ow.job_tree, "close_job"):
            yield create

    def test_spawn_failure_clears_only_own_marker_and_allows_retry(self):
        for error in (FileNotFoundError("missing"), OSError("retry")):
            with self.spawn_boundary(side_effect=error) as create, \
                    patch.object(self.api, "members", return_value=set()):
                with self.assertRaisesRegex(Refused, "role-spawn-failed"):
                    self.start()
                create.assert_called_once()
            self.assertFalse(self.marker.exists())
            self.assertFalse(self.path.exists())
            self.assertEqual(self.stop()["state"], "not-recorded")

    def test_log_open_failure_does_not_leave_incomplete_start(self):
        (self.root / "worker.log").mkdir()
        with patch.object(ow.spawn, "create_job") as create:
            with self.assertRaisesRegex(Refused, "role-spawn-failed"):
                self.start()
            create.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_post_spawn_failure_retains_incomplete_start(self):
        child = Mock(dwProcessId=54321, hProcess=101, hThread=102)
        with self.spawn_boundary(return_value=child), \
                patch.object(self.api, "alive", return_value=False), \
                patch.object(ow.job_tree, "terminate_job", return_value=True) as kill:
            with self.assertRaisesRegex(Refused, "spawn-unverified"):
                self.start()
            kill.assert_called_once_with(303)
        self.assertTrue(self.marker.exists())
        with patch.object(ow.spawn, "open_job", return_value=303), \
                patch.object(self.api, "safe_job"), \
                patch.object(self.api, "members", return_value={54321}):
            with self.assertRaisesRegex(Refused, "incomplete-start"):
                self.stop()
        self.assertTrue(self.marker.exists())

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
        child = Mock(dwProcessId=new_pid, hProcess=101, hThread=102)

        def handoff(source, job, target):
            pending = json.loads(self.path.read_text(encoding="utf-8"))
            journal = json.loads(self.marker.read_text(encoding="utf-8"))
            self.assertEqual(pending["pid"], new_pid)
            self.assertEqual(pending["operator"]["jobName"], journal["jobName"])
            self.assertNotIn("jobHandle", pending["operator"])
            self.api.k.ResumeThread.assert_not_called()
            self.assertEqual((job, target), (303, 101))
            return 202

        with self.spawn_boundary(return_value=child) as create, \
                patch.object(self.api, "process", side_effect=AssertionError("PID reopened")), \
                patch.object(self.api, "safe_job"), \
                patch.object(self.api, "members", return_value={new_pid}), \
                patch.object(self.api, "duplicate", side_effect=handoff), \
                patch.object(self.api, "created", return_value=456), \
                patch.object(self.api, "alive", return_value=True):
            self.assertEqual(self.start(), {"state": "started", "pid": new_pid})
        create.assert_called_once()
        self.api.k.ResumeThread.assert_called_once_with(102)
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


    def write_named_marker(self):
        name = ow.spawn.new_name()
        ow.spawn.publish(self.marker, ow.spawn.journal(name, self.spec))
        return name

    def test_pre_pid_crash_recovers_only_absent_or_empty_named_job(self):
        for job in (0, 303):
            with self.subTest(job=job):
                name = self.write_named_marker()
                with patch.object(ow.spawn, "open_job", return_value=job) as opened, \
                        patch.object(self.api, "safe_job"), \
                        patch.object(self.api, "members", return_value=set()), \
                        patch.object(self.api, "process", side_effect=AssertionError("PID lookup")), \
                        patch.object(ow.job_tree, "terminate_job") as kill:
                    self.assertEqual(self.stop(), {"state": "not-recorded", "killedPids": []})
                    opened.assert_called_once_with(self.api.k, name)
                    kill.assert_not_called()
                self.assertFalse(self.marker.exists())

    def test_unobservable_named_job_or_mismatched_record_refuses(self):
        name = self.write_named_marker()
        with patch.object(ow.spawn, "open_job", side_effect=Refused("incomplete-job-unobservable")), \
                patch.object(ow.job_tree, "terminate_job") as kill:
            with self.assertRaisesRegex(Refused, "incomplete-job-unobservable"):
                self.stop()
            kill.assert_not_called()
        self.write_record()
        with patch.object(ow.spawn, "open_job") as opened:
            with self.assertRaisesRegex(Refused, "role-identity-mismatch"):
                self.stop()
            opened.assert_not_called()
        self.assertEqual(json.loads(self.marker.read_text())["jobName"], name)
        self.assertEqual(json.loads(self.path.read_text()), self.record)

    def test_pending_handle_handoff_can_stop_only_verified_single_root(self):
        name = self.write_named_marker()
        identity = self.record["operator"]
        identity.update(schema=ow.spawn.ROLE_SCHEMA, jobName=name)
        del identity["jobHandle"]
        self.write_record()
        with self.live_role() as members, \
                patch.object(ow.spawn, "open_job", return_value=99) as opened, \
                patch.object(ow.job_tree, "terminate_job", return_value=True) as kill:
            members.side_effect = [{12345}, {12345, 65432}]
            with self.assertRaisesRegex(Refused, "job-membership-unverified"):
                self.stop()
            kill.assert_not_called()
            members.side_effect = [{12345}, {12345}, {12345}, set()]
            self.assertEqual(self.stop(), {"state": "stopped", "pid": 12345,
                                          "killedPids": [12345]})
            kill.assert_called_once_with(99)
            self.api.duplicate.assert_not_called()
            self.assertEqual(opened.call_args.kwargs, {"terminate": True})
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.path.exists())



if __name__ == "__main__":
    unittest.main()
