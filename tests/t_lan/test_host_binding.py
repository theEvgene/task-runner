"""Offline producer and Lenovo host binding checks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.t_lan import helpers
from t_lan.config import has_local_pid_authority, resolve_target_config
from t_lan.relay import _build_host_local_argv, _run_relay
from t_lan import host_local
from t_lan.relay_verify import relay_worker_verify
from t_lan.models import TLanError


class HostBindingTest(unittest.TestCase):
    def test_target_config_does_not_grant_caller_pid_authority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            raw = json.loads(env["cfg_path"].read_text(encoding="utf-8"))
            raw["targets"]["primary"].update(
                caller_host="lenovo", caller_pid_authority="lenovo"
            )
            env["cfg_path"].write_text(json.dumps(raw), encoding="utf-8")
            with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "dell", "T_LAN_PID_AUTHORITY": ""}):
                cfg = resolve_target_config(config_path=env["cfg_path"], target="primary")
                self.assertEqual(cfg["caller_host"], "dell")
                self.assertFalse(has_local_pid_authority(cfg))
            with mock.patch.dict(os.environ, {"T_LAN_HOST_ROLE": "lenovo", "T_LAN_PID_AUTHORITY": "lenovo"}):
                cfg = resolve_target_config(config_path=env["cfg_path"], target="primary")
                self.assertTrue(has_local_pid_authority(cfg))

    def test_relay_script_is_relative_to_authenticated_remote_checkout(self) -> None:
        via = {
            "lenovo_checkout": "C:/only-on-lenovo/task-runner",
            "lenovo_python": "C:/only-on-lenovo/python.exe",
        }
        argv = _build_host_local_argv({"target": "primary"}, via, "diagnose")
        self.assertEqual(argv[:4], [via["lenovo_python"], "-X", "utf8", "scripts/t_lan/host_local.py"])


class HostLocalReceiptTest(unittest.TestCase):
    def test_relay_rejects_wrong_target_and_action(self):
        for response in ({"target": "other", "command": "worker-start"}, {"target": "primary", "command": "recover"}):
            with self.subTest(response=response), mock.patch("t_lan.relay.validate_via_pair"), mock.patch("t_lan.relay._build_host_local_argv", return_value=[]), mock.patch("t_lan.relay.run_short_job", return_value=({}, 0)), mock.patch("t_lan.relay._extract_relay_json", return_value=response):
                with self.assertRaises(TLanError):
                    _run_relay(action="worker-start", cfg={"target": "primary"}, via_cfg={"job_timeout": 10}, via_store=mock.Mock(), relay_op_id="op")

    def test_relay_canary_timeout_preserves_launch_and_recovery(self):
        actions = [{"kind": "wait", "command": "t-lan wait --job-id " + "b" * 32}]
        failure = TLanError("canary_unverified", "Signed result unavailable", exit_code=3, next_actions=actions)
        with mock.patch("t_lan.relay.relay_worker_start", return_value=({"process_started": True}, 0)), mock.patch(
            "t_lan.worker_ops.run_canary", side_effect=failure
        ):
            receipt, rc = relay_worker_verify(
                cfg={"target": "primary"}, store=mock.Mock(),
                via_cfg={"target": "secondary"}, via_store=mock.Mock(),
            )
        self.assertEqual(rc, 3)
        self.assertTrue(receipt["process_started"])
        self.assertFalse(receipt["queue_verified"])
        self.assertEqual(receipt["canary"]["error"]["code"], "canary_unverified")
        self.assertEqual(receipt["next_actions"], failure.next_actions)

    def test_scheduled_task_query_requires_exact_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = str(Path(tmp) / "python.exe")
            config = Path(tmp) / "worker.json"
            launch = str(Path(host_local.worker_launch.__file__).resolve())
            xml = f'<Task xmlns="urn:test"><Actions><Exec><Command>{python}</Command><Arguments>"{launch}" --config "{config}"</Arguments></Exec></Actions></Task>'
            with mock.patch.object(host_local.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=xml)) as query:
                host_local._verify_task_action("schtasks", "task", {"lenovo_python": python}, config, {})
                self.assertEqual(query.call_args.args[0], ["schtasks", "/Query", "/TN", "task", "/XML"])
            with mock.patch.object(host_local.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=xml.replace(str(config), str(config) + "wrong"))):
                with self.assertRaises(TLanError):
                    host_local._verify_task_action("schtasks", "task", {"lenovo_python": python}, config, {})

    def test_live_foreign_worker_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            cfg = json.loads(env["worker_configs"]["primary"].read_text())
            state = Path(cfg["stateDir"])
            state.mkdir(parents=True, exist_ok=True)
            (state / "worker.pid").write_text(json.dumps({"pid": 123, "marker": "wrong", "command": [], "binding": {}}))
            with mock.patch.object(host_local.worker_launch.proc, "is_alive", return_value=True):
                with self.assertRaises(TLanError):
                    host_local._bound_role(state, "worker", cfg)

    def test_external_service_receipt_is_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            config_path = env["worker_configs"]["primary"]
            worker = json.loads(config_path.read_text())
            trigger = Path(tmp) / "triggers"
            trigger.mkdir()
            cfg = {"target": "primary", "worker_config": str(config_path), "queue_dir": worker["queueDir"], "key_file": worker["keyFile"], "worker_state_dir": worker["stateDir"], "host_launcher": {"mode": "local_service", "trigger_dir": str(trigger)}, "wait": 1}
            original_replace = os.replace
            def respond(src, dst):
                original_replace(src, dst)
                request = json.loads(Path(dst).read_text())
                receipt = {"ok": True, "target": request["target"], "request_id": request["request_id"], "launch_receipt": {"outcome": "ready", "roles": []}}
                (trigger / (request["request_id"] + ".done.json")).write_text(json.dumps(receipt))
            with mock.patch.object(host_local.os, "replace", side_effect=respond), mock.patch.object(host_local, "_poll_worker_alive", return_value={"worker": {"alive": True}, "cleaner": {"alive": True}}):
                result, rc = host_local._trigger_out_of_job_launch(cfg)
            self.assertEqual(rc, 0)
            self.assertTrue(result["process_started"])
            self.assertFalse(result["queue_verified"])

    def test_missing_cleaner_refuses_scheduled_launch_and_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            path = env["worker_configs"]["primary"]
            w = json.loads(path.read_text())
            cfg = {"target": "primary", "worker_config": str(path), "queue_dir": w["queueDir"], "key_file": w["keyFile"], "host_launcher": {"mode": "scheduled_task", "task_name": "primary"}, "lenovo_python": w["python"], "wait": 0.01}
            xml = f'<Task><Actions><Exec><Command>{w["python"]}</Command><Arguments>"{Path(host_local.worker_launch.__file__).resolve()}" --config "{path}"</Arguments></Exec></Actions></Task>'
            with mock.patch.object(host_local.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=xml)), mock.patch.object(host_local, "_bound_role", side_effect=lambda state, role, config: {"alive": role == "worker"}) as role:
                result, rc = host_local._trigger_out_of_job_launch(cfg)
            self.assertEqual(rc, 3)
            self.assertFalse(result["process_started"])
            self.assertGreater(role.call_count, 4)

    def test_bound_host_error_survives_relay(self):
        from t_lan import relay
        with mock.patch.object(host_local, "_resolve_host_cfg", return_value={"target": "primary"}), contextlib.redirect_stdout(io.StringIO()) as output:
            rc = host_local.main(["worker-start", "--target", "primary"])
        self.assertEqual(rc, 2)
        inner = json.loads(output.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            via_cfg = resolve_target_config(config_path=env["cfg_path"], target="secondary")
            job_id = "b" * 32
            payload = relay.bridge.build_result_payload(
                job_id, "ok", exit_code=2, stdout=output.getvalue()
            )
            (env["queues"]["secondary"] / "results" / f"{job_id}.json").write_bytes(
                relay.bridge.seal(payload, env["keys"]["secondary"])
            )
            with (
                mock.patch.object(relay, "validate_via_pair"),
                mock.patch.object(relay, "_build_host_local_argv", return_value=[]),
                mock.patch.object(relay, "run_short_job", return_value=({"job_id": job_id}, 1)),
                self.assertRaises(TLanError) as error,
            ):
                relay.relay_worker_start(
                    cfg={"target": "primary"}, via_cfg=via_cfg, via_store=mock.Mock()
                )
            self.assertEqual(error.exception.code, "host_launcher_not_configured")
            self.assertEqual(error.exception.hint, inner["error"]["hint"])

    def test_external_service_requires_cleaner(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = helpers.make_dual_target_env(Path(tmp))
            path = env["worker_configs"]["primary"]
            w = json.loads(path.read_text())
            trigger = Path(tmp) / "triggers"
            trigger.mkdir()
            cfg = {"target": "primary", "worker_config": str(path), "queue_dir": w["queueDir"], "key_file": w["keyFile"], "worker_state_dir": w["stateDir"], "host_launcher": {"mode": "local_service", "trigger_dir": str(trigger)}, "wait": 1}
            original = os.replace
            def respond(src, dst):
                original(src, dst)
                request = json.loads(Path(dst).read_text())
                receipt = {"ok": True, "target": request["target"], "request_id": request["request_id"], "launch_receipt": {"outcome": "ready", "roles": []}}
                (trigger / (request["request_id"] + ".done.json")).write_text(json.dumps(receipt))
            with mock.patch.object(host_local.os, "replace", side_effect=respond), mock.patch.object(host_local, "_poll_worker_alive", return_value={"worker": {"alive": True}, "cleaner": {"alive": False}}):
                result, rc = host_local._trigger_out_of_job_launch(cfg)
            self.assertEqual(rc, 2)
            self.assertFalse(result["process_started"])
