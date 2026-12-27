"""Offline transport tests for the Dell t-jira signed-bridge helper.

Runs the real helper against a temporary signed queue with a fake worker that
seals canned stdout. No live host, network, Jira session, or queue is touched.
"""
import base64
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "t_jira" / "bridge_runner.py"
BRIDGE_DIR = ROOT / "scripts" / "lan_bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import lan_bridge as bridge  # noqa: E402

LAUNCHER = "C:\\lenovo\\skills\\t-jira\\scripts\\resolve.ps1"


class BridgeTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.queue = self.root / "queue"
        self.key_file = self.root / "key.bin"
        self.key_file.write_bytes(os.urandom(32))
        self.key = self.key_file.read_bytes()
        self.job_id = "ab" * 16
        self.cwd = "C:\\lenovo\\skills\\t-jira"

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, parts, **overrides):
        body = {
            "action": "run",
            "queue_dir": str(self.queue),
            "key_file": str(self.key_file),
            "key_format": "raw",
            "cwd": self.cwd,
            "job_id": self.job_id,
            "timeout_seconds": 30,
            "max_output_bytes": 65536,
            "wait_seconds": 5,
            "poll_seconds": 0.1,
            "parts": parts,
            "env": {},
        }
        body.update(overrides)
        return body

    def test_fetch_poll_schedule(self):
        fetch = runpy.run_path(str(HELPER))["_fetch"]
        for interval in (None, 2, 30):
            with self.subTest(interval=interval):
                request = self.request([], wait_seconds=600)
                if interval is None:
                    del request["poll_seconds"]
                else:
                    request["poll_seconds"] = interval
                with patch.object(bridge, "_require_queue", return_value=self.queue), \
                     patch.object(bridge, "read", side_effect=[None] * 4 + [b"result"]), \
                     patch.object(bridge, "open_envelope", return_value={}), \
                     patch.object(bridge.time, "sleep") as sleep:
                    fetch(request, self.key, self.job_id)
                expected = [0.25, 0.5, 1, 2] if interval is None else [interval] * 4
                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected)

    def start(self, request):
        process = subprocess.Popen(
            [sys.executable, str(HELPER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        process.stdin.write(json.dumps(request).encode("utf-8"))
        process.stdin.close()
        process.stdin = None
        return process

    def finish(self, process, timeout=20):
        out, err = process.communicate(timeout=timeout)
        body = json.loads(out.decode("utf-8")) if out.strip() else None
        return process.returncode, body, err.decode("utf-8", "replace")

    def seal(self, stdout, job_id=None, exit_code=0):
        target = job_id or self.job_id
        result = bridge.build_result_payload(
            target,
            "completed",
            exit_code=exit_code,
            stdout=stdout,
            stderr="",
            started_at="t0",
            finished_at="t1",
        )
        bridge.publish(str(self.queue / "results"), target, bridge.seal(result, self.key))

    def wait_for_job(self, job_id=None, timeout=10):
        target = job_id or self.job_id
        path = self.queue / "jobs" / f"{target}.json"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file():
                return bridge.open_envelope(
                    bridge.read(str(self.queue / "jobs"), target),
                    self.key,
                    "job",
                    target,
                )
            time.sleep(0.02)
        self.fail("helper did not publish the signed job")

    def test_run_renders_declared_powershell_and_returns_receipt(self):
        terms = '["alpha","beta"]'
        request = self.request(
            [
                LAUNCHER,
                "search",
                "--instance",
                "jira3",
                "--project",
                "LEL",
                "--terms",
                {"env": "T_JIRA_BRIDGE_ARG_5"},
            ],
            env={"T_JIRA_BRIDGE_ARG_5": terms},
        )
        process = self.start(request)
        job = self.wait_for_job()
        self.assertTrue(job["command"].startswith(
            'powershell.exe -NoProfile -NonInteractive -Command "'))
        self.assertIn("resolve.ps1'", job["command"])
        self.assertIn("$env:T_JIRA_BRIDGE_ARG_5", job["command"])
        self.assertIn(
            base64.b64encode(terms.encode()).decode(),
            job["command"],
        )
        self.assertEqual(job["command"].count('"'), 2)
        self.assertTrue(job["command"].endswith('"'))
        self.assertEqual(job["working_directory"], self.cwd)
        self.assertEqual(job["expected_working_directory"], self.cwd)
        self.assertEqual(job["dialect"], "powershell")

        self.seal(json.dumps({"ok": True, "key": "LEL-9"}))
        code, body, err = self.finish(process)
        self.assertEqual(code, 0, err)
        self.assertTrue(body["ok"])
        self.assertEqual(body["job_id"], self.job_id)
        self.assertEqual(json.loads(body["payload"]["stdout"])["key"], "LEL-9")

    def test_fetch_reads_the_original_id_without_publishing(self):
        self.seal(json.dumps({"op_id": "op1", "state": "Completed"}))
        code, body, err = self.finish(
            self.start(self.request(
                [], action="fetch", job_id=self.job_id, wait_seconds=2
            ))
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(body["ok"])
        self.assertFalse((self.queue / "jobs" / f"{self.job_id}.json").exists())

    def test_unicode_values_and_receipts_round_trip(self):
        summary = "Проверка ёлки"
        request = self.request(
            [
                LAUNCHER,
                "create-subtask",
                "--op-id",
                "op9",
                "--parent",
                "LEL-1",
                "--summary",
                {"env": "T_JIRA_BRIDGE_ARG_6"},
                "--mode",
                "lenovo-local",
            ],
            env={"T_JIRA_BRIDGE_ARG_6": summary},
        )
        process = self.start(request)
        job = self.wait_for_job()
        self.assertIn(base64.b64encode(summary.encode()).decode(), job["command"])
        receipt = {"op_id": "op9", "state": "AwaitingConfirmation", "summary": summary}
        self.seal(json.dumps(receipt, ensure_ascii=False))
        code, body, err = self.finish(process)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(body["payload"]["stdout"])["summary"], summary
        )

    def test_expired_wait_is_exit_3_unknown(self):
        code, body, err = self.finish(
            self.start(self.request([LAUNCHER, "read-fields"], wait_seconds=0.2))
        )
        self.assertEqual(code, 3, err)
        self.assertFalse(body["ok"])
        self.assertEqual(body["outcome"], "timeout")
        self.assertEqual(body["error"]["code"], "bridge_wait_timeout")
        self.assertEqual(body["job_id"], self.job_id)

    def test_expired_fetch_wait_keeps_the_original_job_id(self):
        self.queue.mkdir(parents=True, exist_ok=True)
        code, body, err = self.finish(
            self.start(self.request(
                [], action="fetch", job_id=self.job_id, wait_seconds=0.2
            ))
        )
        self.assertEqual(code, 3, err)
        self.assertFalse(body["ok"])
        self.assertEqual(body["outcome"], "timeout")
        self.assertEqual(body["error"]["code"], "bridge_wait_timeout")
        self.assertEqual(body["job_id"], self.job_id)
        self.assertFalse((self.queue / "jobs" / f"{self.job_id}.json").exists())

    def test_transport_unsafe_quote_refuses_before_publish(self):
        request = self.request([LAUNCHER, "read-fields", "--issue", 'LEL-"1'])
        code, body, err = self.finish(self.start(request))
        self.assertEqual(code, 2, err)
        self.assertFalse(body["ok"])
        self.assertFalse((self.queue / "jobs" / f"{self.job_id}.json").exists())

    def test_relative_paths_and_bad_actions_refuse(self):
        for override in (
            {"queue_dir": "relative"},
            {"action": "sideways"},
            {"job_id": "nothex"},
        ):
            code, body, err = self.finish(
                self.start(self.request([LAUNCHER, "read-fields"], **override))
            )
            self.assertEqual(code, 2, err)
            self.assertFalse(body["ok"])
        self.assertNotIn("key.bin", json.dumps(body))


if __name__ == "__main__":
    unittest.main()
