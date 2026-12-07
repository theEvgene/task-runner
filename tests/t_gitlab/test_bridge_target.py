"""Public CLI target contracts: real signing, durable routing and same-job recovery.

Submission fixtures double the external PowerShell parser only, explicitly;
the native parser/Windows worker are outside these portable contracts.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bridge_target_fixtures import TargetFixture, URL, bridge, parser_double
from t_gitlab.chunks import write_chunks
from t_gitlab.gitlab_client import GitLabClient


class BridgeTargetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.fixture = TargetFixture(Path(self.temp.name))

    def tearDown(self):
        self.temp.cleanup()

    def assert_pending(self, code, payload, op_id):
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["error"]["code"], "bridge_fetch_timeout")
        record = self.fixture.store.get_operation(op_id)
        self.assertEqual(payload["error"]["details"]["job_id"], record["job_id"])
        self.assertEqual(payload["op_id"], op_id)
        if record.get("bridge_target"):
            self.assertEqual(payload["job_id"], record["job_id"])
            self.assertEqual(payload["target"], record["bridge_target"])
        return record

    def test_selected_profile_signs_one_job_with_all_remote_fields_and_no_key_material(self):
        f, op_id = self.fixture, "target-profile"
        code, result = f.submit(op_id)
        record = self.assert_pending(code, result, op_id)
        self.assertEqual(result["target"], "secondary")
        self.assertEqual(json.loads(f.log_file.read_text(encoding="utf-8").splitlines()[-1])["target"], "secondary")
        self.assertEqual(record["bridge_target"], "secondary")
        self.assertIsInstance(record["bridge_route"], dict)
        self.assertEqual(record["bridge_route"]["key_format"], "base64")
        self.assertEqual(record["bridge_route"]["queue_dir"], str(f.queues["secondary"]))
        self.assertEqual(record["target"], URL)
        self.assertEqual(len(f.job_files("primary")), 0)
        self.assertEqual(len(f.job_files("secondary")), 1)
        payload = f.job(op_id)
        selected = f.config["targets"]["secondary"]
        self.assertEqual(payload["working_directory"], selected["lenovo_checkout"])
        self.assertEqual(payload["expected_working_directory"], selected["lenovo_checkout"])
        self.assertEqual(payload["receipt_script_path"], selected["lenovo_checkout"] + r"\scripts\t-gitlab.py")
        self.assertEqual(payload["timeout_seconds"], selected["job_timeout_seconds"])
        self.assertEqual(payload["max_output_bytes"], selected["max_output_bytes"])
        self.assertEqual(payload["dialect"], "powershell")
        for value in (selected["lenovo_python"], selected["shared_lenovo_dir"] + r"\t-gitlab-chunks"):
            self.assertIn(value, payload["command"])
        with self.assertRaises(bridge.ProtocolError):
            bridge.open_envelope(f.job_files("secondary")[0].read_bytes(), f.keys["primary"], "job", record["job_id"])
        public = "".join(f.outputs) + f.log_file.read_text(encoding="utf-8")
        for key_file in f.key_files.values():
            self.assertNotIn(str(key_file), public)
        visible = public + f.store.path.read_text(encoding="utf-8")
        for key in f.keys.values():
            self.assertNotIn(base64.b64encode(key).decode("ascii"), visible)
            self.assertNotIn(key.hex(), visible)

    def test_same_explicit_route_is_allowed_and_conflicting_values_refuse_before_key_read(self):
        f = self.fixture
        self.assert_pending(*f.submit("same-explicit", extra=f.explicit_args()), "same-explicit")
        before = f.queue_bytes()
        for index, args in enumerate((
            ["--queue", str(f.queues["primary"])],
            ["--key-file", str(f.key_files["primary"])],
            ["--key-format", "raw"],
            ["--lenovo-checkout", r"C:\Other\Checkout"],
            ["--lenovo-python", r"C:\Other\python.exe"],
            ["--shared-dell-dir", str(f.root / "other-share")],
            ["--shared-lenovo-dir", r"R:\Other\Share"],
        )):
            op_id = f"target-conflict-{index}"
            with self.subTest(args=args), mock.patch.object(bridge, "load_key", side_effect=AssertionError("must refuse before key read")):
                code, payload = f.cli(*f.approve_args(op_id), *f.named_args(), *args)
            self.assertEqual(code, 2, payload)
            self.assertEqual(payload["error"]["code"], "bridge_target_conflict")
            self.assertEqual(payload["op_id"], op_id)
            self.assertEqual(payload["target"], "secondary")
            self.assertIsNone(f.store.get_operation(op_id))
            self.assertEqual(f.queue_bytes(), before)

    def test_unknown_profile_cannot_fall_back_to_complete_explicit_connection(self):
        f = self.fixture
        with mock.patch.object(bridge, "load_key", side_effect=AssertionError("unknown target must not read keys")):
            code, payload = f.cli(*f.approve_args("missing-target"), *f.named_args("not-declared"), *f.explicit_args())
        self.assertEqual(code, 2, payload)
        self.assertEqual(payload["error"]["code"], "target_not_found")
        self.assertEqual(f.store.load()["operations"], {})
        self.assertEqual(f.queue_bytes(), {})

    def test_timeout_and_omitted_target_reuse_original_job_after_profile_changes(self):
        f, op_id = self.fixture, "restore-target"
        f.config["default_target"] = "secondary"
        f.write_config()
        record = self.assert_pending(*f.submit(op_id), op_id)
        original_job, route = record["job_id"], record["bridge_route"]
        f.config["default_target"] = "primary"
        f.config["targets"]["secondary"] = dict(f.config["targets"]["primary"])
        f.write_config()
        f.complete(op_id, target="primary")  # Same id on another signed queue is not our result.
        for _ in range(2):
            record = self.assert_pending(*f.cli("resume", "--op-id", op_id), op_id)
            self.assertEqual(record["job_id"], original_job)
            self.assertEqual(record["bridge_route"], route)
        self.assertEqual(len(f.job_files("secondary")), 1)
        self.assertEqual(len(f.job_files("primary")), 0)
        f.complete(op_id)
        f.config_path.unlink()
        code, result = f.cli("resume", "--op-id", op_id)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["job_id"], original_job)
        self.assertEqual(result["op_id"], op_id)
        self.assertEqual(result["target"], "secondary")
        self.assertEqual(result["fixture_route"], "secondary")
        self.assertEqual(f.store.get_operation(op_id)["bridge_route"], route)

    def test_repeating_original_command_keeps_job_and_saved_route_without_target_flags(self):
        f, op_id = self.fixture, "repeat-target"
        first = self.assert_pending(*f.submit(op_id), op_id)
        f.config_path.unlink()
        with parser_double() as parser:
            again = self.assert_pending(*f.cli(*f.approve_args(op_id)), op_id)
        self.assertEqual(again["job_id"], first["job_id"])
        self.assertEqual(again["bridge_route"], first["bridge_route"])
        parser.assert_not_called()
        self.assertEqual(len(f.job_files("secondary")), 1)
        self.assertEqual(len(f.job_files("primary")), 0)

    def test_status_and_completed_cache_refuse_explicit_target_without_mutating_record(self):
        f, op_id = self.fixture, "cache-target"
        self.assert_pending(*f.submit(op_id), op_id)
        for completed in (False, True):
            if completed:
                f.complete(op_id)
                for _ in range(2):
                    code, receipt = f.cli("resume", "--op-id", op_id)
                    self.assertEqual(code, 0, receipt)
                    self.assertEqual(receipt["target"], "secondary")
                    self.assertEqual(receipt["op_id"], op_id)
                    self.assertEqual(receipt["job_id"], f.store.get_operation(op_id)["job_id"])
            code, status = f.cli("status", "--op-id", op_id)
            self.assertEqual(code, 0 if completed else 3, status)
            self.assertEqual(status["target"], "secondary")
            self.assertEqual(status["op_id"], op_id)
            self.assertEqual(status["job_id"], status["operation"]["job_id"])
            before = f.store.path.read_bytes()
            queue_before = f.queue_bytes()
            for args in (["status", "--op-id", op_id], ["resume", "--op-id", op_id], f.approve_args(op_id)):
                with self.subTest(completed=completed, command=args[0]), mock.patch.object(
                        bridge, "load_key", side_effect=AssertionError("conflict must precede key read/cache")):
                    code, result = f.cli(*args, *f.named_args("primary"))
                self.assertEqual(code, 2, result)
                self.assertEqual(result["error"]["code"], "bridge_target_conflict")
                self.assertEqual(result["target"], "secondary")
                self.assertEqual(result["op_id"], op_id)
                self.assertEqual(result["job_id"], status["job_id"])
                self.assertEqual(f.store.path.read_bytes(), before)
                self.assertEqual(f.queue_bytes(), queue_before)

    def test_explicit_config_drift_conflicts_but_status_without_config_is_offline(self):
        f, op_id = self.fixture, "drift-target"
        record = self.assert_pending(*f.submit(op_id), op_id)
        f.config["targets"]["secondary"]["queue_dir"] = str(f.queues["primary"])
        f.write_config()
        before = f.store.path.read_bytes()
        with mock.patch.object(bridge, "load_key", side_effect=AssertionError("config drift must refuse before key read")):
            code, result = f.cli("resume", "--op-id", op_id, *f.named_args())
            self.assertEqual(code, 2, result)
            self.assertEqual(result["error"]["code"], "bridge_target_conflict")
            self.assertEqual(f.store.path.read_bytes(), before)
            f.config_path.unlink()
            code, status = f.cli("status", "--op-id", op_id)
        self.assertEqual(code, 3, status)
        self.assertEqual(status["operation"]["bridge_target"], "secondary")
        self.assertEqual(status["operation"]["job_id"], record["job_id"])
        self.assertEqual(status["target"], "secondary")
        self.assertEqual(status["op_id"], op_id)
        self.assertEqual(status["job_id"], record["job_id"])
        self.assertEqual(f.store.path.read_bytes(), before)
        recovery = status["next_actions"][0]
        self.assertEqual(recovery["kind"], "resume")
        self.assertEqual(recovery["args"]["state_dir"], str(f.state_dir))
        replay = ["resume"]
        for key, value in recovery["args"].items():
            replay += ["--" + key.replace("_", "-"), str(value)]
        self.assert_pending(*f.cli(*replay, with_state=False), op_id)

    def test_wrong_key_result_is_not_success_and_never_reroutes_or_resubmits(self):
        f, op_id = self.fixture, "wrong-result-key"
        record = self.assert_pending(*f.submit(op_id), op_id)
        f.complete(op_id, signing_target="primary")
        code, result = f.cli("resume", "--op-id", op_id)
        self.assertNotEqual(code, 0, result)
        self.assertFalse(result["ok"])
        self.assertEqual(f.store.get_operation(op_id)["job_id"], record["job_id"])
        self.assertEqual(len(f.job_files("secondary")), 1)
        self.assertEqual(len(f.job_files("primary")), 0)

    def test_legacy_config_and_manual_flags_keep_original_resume_contract(self):
        f = self.fixture
        block = f.config["targets"]["primary"]
        legacy = f.root / "lan-bridge.json"
        legacy.write_text(json.dumps({"schema": "task-runner/lan-bridge-config/1", **block}), encoding="utf-8")
        for op_id, connection in (("legacy-config", ["--config", str(legacy)]),
                                  ("legacy-manual", [*f.explicit_args("primary"), "--wait", "0.04", "--poll", "0.005"])):
            with self.subTest(op_id=op_id):
                with parser_double():
                    record = self.assert_pending(*f.cli(*f.approve_args(op_id), *connection), op_id)
                self.assertEqual(record["target"], URL)
                self.assertNotIn("bridge_route", record)
                f.complete(op_id, target="primary")
                code, result = f.cli("resume", "--op-id", op_id, *connection)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["job_id"], record["job_id"])
        self.assertEqual(len(f.job_files("primary")), 2)
        self.assertEqual(len(f.job_files("secondary")), 0)

    def test_worker_timeout_reconciles_on_saved_target_with_one_read_only_job(self):
        f, op_id = self.fixture, "reconcile-target"
        record = self.assert_pending(*f.submit(op_id), op_id)
        original_job = record["job_id"]
        result = bridge.build_result_payload(original_job, "failed", exit_code=-1, timed_out=True)
        bridge.publish(str(f.queues["secondary"] / "results"), original_job,
                       bridge.seal(result, f.keys["secondary"]))
        f.config_path.unlink()
        with parser_double():
            code, result = f.cli("resume", "--op-id", op_id)
        self.assertEqual(code, 3, result)
        self.assertEqual(result["error"]["code"], "bridge_reconcile_timeout")
        saved = f.store.get_operation(op_id)
        reconcile_job = saved["reconcile_job_id"]
        self.assertNotEqual(reconcile_job, original_job)
        raw = (f.queues["secondary"] / "jobs" / f"{reconcile_job}.json").read_bytes()
        request = bridge.open_envelope(raw, f.keys["secondary"], "job", reconcile_job)
        self.assertIn("resume", request["command"])
        self.assertIn("--reconcile-file", request["command"])
        self.assertEqual(request["working_directory"], record["bridge_route"]["lenovo_checkout"])
        staged = [Path(path) for path in saved["reconcile_staged_files"]]
        self.assertEqual(len(staged), 1)
        self.assertTrue(staged[0].is_relative_to(Path(record["bridge_route"]["shared_dell_dir"])))
        self.assertEqual(json.loads(staged[0].read_text(encoding="utf-8"))["command"], "approve")
        with parser_double() as parser:
            code, result = f.cli("resume", "--op-id", op_id)
        self.assertEqual(code, 3, result)
        parser.assert_not_called()
        self.assertEqual(f.store.get_operation(op_id)["reconcile_job_id"], reconcile_job)
        receipt = {"schema": "t-gitlab/1", "ok": True, "command": "approve", "op_id": op_id,
                   "verified": True, "reconciled": True, "applied": True}
        result = bridge.build_result_payload(reconcile_job, "completed", exit_code=0, stdout=json.dumps(receipt))
        bridge.publish(str(f.queues["secondary"] / "results"), reconcile_job,
                       bridge.seal(result, f.keys["secondary"]))
        code, result = f.cli("resume", "--op-id", op_id)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["target"], "secondary")
        self.assertEqual(f.store.get_operation(op_id)["job_id"], original_job)
        self.assertEqual(len(f.job_files("secondary")), 2)
        self.assertEqual(len(f.job_files("primary")), 0)

    def test_two_processes_same_operation_cannot_claim_different_targets(self):
        f, op_id = self.fixture, "concurrent-target"
        program = ("import sys\nsys.path.insert(0, sys.argv.pop(1))\n"
                   "from bridge_target_fixtures import parser_double\n"
                   "from t_gitlab.cli import main\n"
                   "with parser_double():\n    raise SystemExit(main(sys.argv[1:]))\n")
        children = []
        try:
            for name in ("primary", "secondary"):
                argv = [sys.executable, "-c", program, str(Path(__file__).parent),
                        *f.approve_args(op_id), *f.named_args(name), "--state-dir", str(f.state_dir),
                        "--log-file", str(f.log_file)]
                children.append(subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                 text=True, encoding="utf-8"))
            results = []
            for child in children:
                out, err = child.communicate(timeout=10)
                self.assertEqual(err, "", err)
                results.append((child.returncode, json.loads(out)))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
        self.assertEqual(sorted(code for code, _ in results), [2, 3], results)
        conflict = next(result for code, result in results if code == 2)
        self.assertEqual(conflict["error"]["code"], "bridge_target_conflict")
        record = f.store.get_operation(op_id)
        self.assertEqual(sum(len(f.job_files(name)) for name in ("primary", "secondary")), 1)
        self.assertEqual(len(f.job_files(record["bridge_target"])), 1)
        self.assertEqual(f.job(op_id, target=record["bridge_target"])["id"], record["job_id"])

    def test_help_validate_and_plan_preserve_named_target_without_transport(self):
        f = self.fixture
        with mock.patch.object(bridge, "load_key", side_effect=AssertionError("offline discovery must not read keys")):
            code, help_result = f.cli("--help", "--json")
            self.assertEqual(code, 0, help_result)
            self.assertIn("--target", {opt["name"] for opt in help_result["common_options"]})
            code, validated = f.cli("validate", "--target-command", "overview", "--url", URL,
                                    "--op-id", "validate-target", *f.named_args())
            self.assertEqual(code, 0, validated)
            self.assertEqual(validated["target"], "secondary")
            self.assertEqual(validated["op_id"], "validate-target")
            action = validated["next_actions"][0]
            self.assertEqual(action["args"]["target"], "secondary")
            self.assertEqual(action["args"]["config"], str(f.config_path))
            self.assertIn("--target", action["command"])
            code, planned = f.cli("overview", "--url", URL, "--plan", *f.named_args())
            self.assertEqual(code, 0, planned)
            self.assertTrue(planned["planned"])
        self.assertEqual(f.queue_bytes(), {})

    def test_read_chunk_uses_only_selected_shared_directory_without_key_read(self):
        f = self.fixture
        for name in ("primary", "secondary"):
            shared = Path(f.config["targets"][name]["shared_dell_dir"])
            write_chunks(kind="target-test", payload=name, handle="same-handle",
                         chunk_dir=shared / "t-gitlab-chunks")
        with mock.patch.object(bridge, "load_key", side_effect=AssertionError("local chunk read must not load a key")):
            code, result = f.cli("read-chunk", "--handle", "same-handle", "--chunk", "1", *f.named_args())
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"], "secondary")
        self.assertEqual(result["target"], "secondary")
        self.assertIsInstance(result["op_id"], str)
        self.assertTrue(result["op_id"])
        self.assertEqual(f.queue_bytes(), {})

    def test_named_target_cannot_switch_into_local_gitlab_execution(self):
        f = self.fixture
        with mock.patch.object(GitLabClient, "_run_subprocess", side_effect=AssertionError("must not execute GitLab locally")):
            code, result = f.cli("overview", "--url", URL, "--mode", "lenovo-local", *f.named_args())
        self.assertEqual(code, 2, result)
        self.assertFalse(result["ok"])
        self.assertEqual(f.queue_bytes(), {})

    def test_unmocked_missing_powershell_parser_still_refuses_before_enqueue(self):
        if bridge._syn._find_powershell() is not None:
            self.skipTest("Absent-parser contract requires an environment without a PowerShell runtime")
        f = self.fixture
        code, result = f.cli(*f.approve_args("real-parser-gate"), *f.named_args())
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "bridge_command_unsafe")
        self.assertEqual(f.queue_bytes(), {})
        record = f.store.get_operation("real-parser-gate") or {}
        self.assertIsNone(record.get("job_id"))
        self.assertNotEqual(record.get("status"), "completed")


if __name__ == "__main__":
    unittest.main()
