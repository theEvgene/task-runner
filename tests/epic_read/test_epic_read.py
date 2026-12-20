"""Offline transport contract tests for the signed epic read CLI (AC1).

Every test uses a temporary signed queue, an ephemeral key, and sealed
fixtures. No live queue, Lenovo host, Jira/GitLab session, or worker process
is touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import epic_read  # noqa: E402
from t_lan import TARGETS_CONFIG_SCHEMA  # noqa: E402
from t_lan._foundation import bridge  # noqa: E402

SCRIPT = SCRIPTS_DIR / "epic_read.py"
JOB_ID = "0123456789abcdef0123456789abcdef"


def _new_job_id(seed: int) -> str:
    return hashlib.sha256(f"epic-read-test-{seed}".encode()).hexdigest()[:32]


class EpicReadTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.queue = self.root / "queue"
        for sub in ("jobs", "results", "claims", "starts", "releases", "reservations"):
            (self.queue / sub).mkdir(parents=True, exist_ok=True)
        self.checkout = self.root / "lenovo-checkout"
        self.checkout.mkdir(parents=True, exist_ok=True)
        key_file = self.root / "keys" / "primary.key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        self.key = os.urandom(32)
        key_file.write_bytes(self.key)
        self.cfg_path = self.root / "targets.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "schema": TARGETS_CONFIG_SCHEMA,
                    "default_target": "primary",
                    "targets": {
                        "primary": {
                            "queue_dir": str(self.queue),
                            "key_file": str(key_file),
                            "key_format": "raw",
                            "lenovo_checkout": str(self.checkout),
                            "lenovo_python": "python",
                            "wait_seconds": 5.0,
                            "poll_seconds": 0.05,
                            "job_timeout_seconds": 120,
                            "max_output_bytes": 65536,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def call_main(self, argv: list[str]) -> tuple[int, dict, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = epic_read.main(argv)
        raw = buf.getvalue()
        return rc, json.loads(raw), raw

    def publish_result(
        self,
        job_id: str,
        stdout: str,
        *,
        status: str = "completed",
        exit_code: int = 0,
        timed_out: bool = False,
        truncated: bool = False,
    ) -> None:
        payload = bridge.build_result_payload(
            job_id,
            status,
            exit_code=exit_code,
            stdout=stdout,
            stderr="",
            started_at="t0",
            finished_at="t1",
            timed_out=timed_out,
            output_truncated=truncated,
        )
        bridge.publish(str(self.queue / "results"), job_id, bridge.seal(payload, self.key))

    def jobs_count(self) -> int:
        return len(list((self.queue / "jobs").glob("*.json")))

    def results_count(self) -> int:
        return len(list((self.queue / "results").glob("*.json")))

    def worker_json(self, **overrides) -> str:
        body = {
            "schema": "epic-batch/1",
            "ok": True,
            "summary": {"epic": "LEL-42", "subtasks": 3, "linked_mrs": 1},
            "details": {
                "subtasks": [{"key": "LEL-43", "summary": "DTO"}],
                "mr_diffs": {"!77": {"files": ["openapi.yaml", "dto.ts"]}},
            },
            "addressable": {"subtasks": "details.subtasks", "mr_diffs": "details.mr_diffs"},
        }
        body.update(overrides)
        return json.dumps(body, separators=(",", ":"))

    # -- command construction and plan -------------------------------------

    def test_plan_renders_repo_root_command_without_queue_or_key_access(self) -> None:
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--epic", "LEL-42", "--plan"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(body["planned"])
        self.assertEqual(body["schema"], "epic-read/1")
        self.assertEqual(body["epic"], "LEL-42")
        self.assertEqual(body["target"], "primary")
        self.assertFalse(body["resumed"])
        self.assertFalse(body["resubmit_performed"])
        self.assertEqual(body["argv"], ["python", "scripts/epic_batch.py", "--epic", "LEL-42"])
        self.assertEqual(body["working_directory"], str(self.checkout))
        self.assertEqual(body["expected_working_directory"], str(self.checkout))
        self.assertEqual(body["timeout_seconds"], 120)
        self.assertEqual(body["max_output_bytes"], 65536)
        self.assertTrue(body["transport_command"].startswith("powershell.exe "))
        self.assertIn("'scripts/epic_batch.py'", body["transport_command"])
        self.assertIn("'--epic' 'LEL-42'", body["transport_command"])
        self.assertEqual(self.jobs_count(), 0)
        self.assertEqual(self.results_count(), 0)

    def test_max_output_1024_forwards_worker_max_bytes_and_1023_is_refused(self) -> None:
        def assert_worker_max_bytes(argv: list[str]) -> None:
            self.assertIn("--max-bytes", argv)
            idx = argv.index("--max-bytes")
            self.assertEqual(argv[idx + 1], "1024")

        rc, planned, _ = self.call_main(
            [
                "--config", str(self.cfg_path), "--epic", "LEL-42",
                "--max-output", "1024", "--plan",
            ]
        )
        self.assertEqual(rc, 0, planned)
        self.assertTrue(planned["planned"])
        self.assertEqual(planned["max_output_bytes"], 1024)
        assert_worker_max_bytes(planned["argv"])
        self.assertIn("'--max-bytes' '1024'", planned["transport_command"])
        self.assertEqual(self.jobs_count(), 0)

        self.publish_result(JOB_ID, self.worker_json())
        with patch.object(epic_read.bridge, "generate_job_id", return_value=JOB_ID):
            rc, submitted, _ = self.call_main(
                [
                    "--config", str(self.cfg_path), "--epic", "LEL-42",
                    "--max-output", "1024",
                ]
            )
        self.assertEqual(rc, 0, submitted)
        self.assertEqual(self.jobs_count(), 1)
        job_payload = bridge.open_envelope(
            bridge.read(str(self.queue / "jobs"), JOB_ID), self.key, "job", JOB_ID
        )
        self.assertEqual(job_payload["max_output_bytes"], 1024)
        self.assertIn("'--max-bytes' '1024'", job_payload["command"])

        rc, refused_plan, _ = self.call_main(
            [
                "--config", str(self.cfg_path), "--epic", "LEL-42",
                "--max-output", "1023", "--plan",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertFalse(refused_plan["ok"])
        self.assertEqual(self.jobs_count(), 1)

        with patch.object(epic_read.bridge, "publish", side_effect=AssertionError("publish must not be called")):
            rc, refused_submit, _ = self.call_main(
                [
                    "--config", str(self.cfg_path), "--epic", "LEL-42",
                    "--max-output", "1023",
                ]
            )
        self.assertEqual(rc, 2)
        self.assertFalse(refused_submit["ok"])
        self.assertEqual(self.jobs_count(), 1)
        self.assertEqual(self.results_count(), 1)

    def test_plan_alias_dry_run_and_invalid_cli_arguments(self) -> None:
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--epic", "LEL-42", "--dry-run"]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(body["planned"])

        cases = [
            ([], "epic_or_job_id_required"),
            (["--epic", "LEL-42; rm -rf"], "invalid_epic"),
            (["--job-id", "not-a-job-id"], "invalid_job_id"),
            (["--epic", "LEL-42", "--job-id", JOB_ID, "--plan"], "plan_unsupported_for_job_id"),
        ]
        for argv, expected_code in cases:
            with self.subTest(argv=argv):
                rc, body, _ = self.call_main(argv)
                self.assertEqual(rc, 2)
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"]["code"], expected_code)

    def test_submit_requires_existing_queue_and_does_not_resubmit_on_missing_queue(self) -> None:
        missing_cfg = self.root / "missing-queue-targets.json"
        raw = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        raw["targets"]["primary"]["queue_dir"] = str(self.root / "does-not-exist")
        missing_cfg.write_text(json.dumps(raw), encoding="utf-8")
        rc, body, _ = self.call_main(["--config", str(missing_cfg), "--epic", "LEL-42"])
        self.assertEqual(rc, 2)
        self.assertEqual(body["error"]["code"], "queue_missing")
        self.assertFalse(body["resubmit_performed"])

    # -- one signed job and verified result ---------------------------------

    def test_submit_publishes_exactly_one_signed_job_and_parses_bounded_result(self) -> None:
        self.publish_result(JOB_ID, self.worker_json())
        with patch.object(epic_read.bridge, "generate_job_id", return_value=JOB_ID):
            rc, body, _ = self.call_main(["--config", str(self.cfg_path), "--epic", "LEL-42"])

        self.assertEqual(rc, 0)
        self.assertEqual(self.jobs_count(), 1)
        job_payload = bridge.open_envelope(
            bridge.read(str(self.queue / "jobs"), JOB_ID), self.key, "job", JOB_ID
        )
        self.assertTrue(job_payload["command"].startswith("powershell.exe "))
        self.assertIn("'scripts/epic_batch.py'", job_payload["command"])
        self.assertIn("'--epic' 'LEL-42'", job_payload["command"])
        self.assertEqual(job_payload["working_directory"], str(self.checkout))
        self.assertEqual(job_payload["expected_working_directory"], str(self.checkout))
        self.assertEqual(job_payload["dialect"], "powershell")
        self.assertEqual(job_payload["timeout_seconds"], 120)
        self.assertEqual(job_payload["max_output_bytes"], 65536)
        self.assertEqual(job_payload["return_files"], [])

        self.assertTrue(body["ok"])
        self.assertEqual(body["schema"], "epic-read/1")
        self.assertEqual(body["job_id"], JOB_ID)
        self.assertFalse(body["resumed"])
        self.assertTrue(body["mac_verified"])
        self.assertFalse(body["partial_failure"])
        self.assertFalse(body["limit_exceeded"])
        self.assertEqual(body["summary"], {"epic": "LEL-42", "subtasks": 3, "linked_mrs": 1})
        self.assertIn("mr_diffs", body["details"])
        self.assertEqual(body["classification"]["outcome"], "success")
        self.assertEqual(body["worker_meta"]["schema"], "epic-batch/1")
        self.assertIn("addressable", body["worker_meta"])
        self.assertEqual(body["next_actions"], [])

    def test_timeout_then_same_job_id_resume_fetches_without_resubmitting(self) -> None:
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")

        def run_cli(*args: str) -> tuple[int, dict]:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), *args],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                env=env,
                check=False,
            )
            self.assertTrue(proc.stdout.strip(), proc.stderr)
            return proc.returncode, json.loads(proc.stdout)

        rc, timed_out = run_cli(
            "--config", str(self.cfg_path), "--epic", "LEL-42",
            "--wait", "0.2", "--poll", "0.05",
        )
        self.assertEqual(rc, 3)
        self.assertFalse(timed_out["ok"])
        self.assertEqual(timed_out["error"]["code"], "bridge_fetch_timeout")
        job_id = timed_out["job_id"]
        self.assertRegex(job_id, r"^[0-9a-f]{32}$")
        self.assertFalse(timed_out["resubmit_performed"])
        self.assertFalse(timed_out["resumed"])
        self.assertIn("do NOT resubmit", timed_out["error"]["message"])
        self.assertEqual(self.jobs_count(), 1)
        job_file = self.queue / "jobs" / f"{job_id}.json"
        before = job_file.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        resume_action = timed_out["next_actions"][0]
        self.assertEqual(resume_action["kind"], "resume")
        self.assertIn(f"--job-id {job_id}", resume_action["command"])
        self.assertIn("--config", resume_action["command"])

        rc, resumed_timeout = run_cli(
            "--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42",
            "--wait", "0.2", "--poll", "0.05",
        )
        self.assertEqual(rc, 3)
        self.assertEqual(resumed_timeout["error"]["code"], "bridge_fetch_timeout")
        self.assertEqual(resumed_timeout["job_id"], job_id)
        self.assertTrue(resumed_timeout["resumed"])
        self.assertFalse(resumed_timeout["resubmit_performed"])
        self.assertEqual(self.jobs_count(), 1)
        self.assertEqual(hashlib.sha256(job_file.read_bytes()).hexdigest(), before_sha)

        self.publish_result(job_id, self.worker_json())
        rc, resumed = run_cli(
            "--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42",
            "--wait", "2", "--poll", "0.05",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(resumed["ok"])
        self.assertTrue(resumed["resumed"])
        self.assertTrue(resumed["mac_verified"])
        self.assertEqual(resumed["job_id"], job_id)
        self.assertEqual(resumed["summary"]["epic"], "LEL-42")
        self.assertEqual(self.jobs_count(), 1)
        self.assertEqual(hashlib.sha256(job_file.read_bytes()).hexdigest(), before_sha)

    # -- partial failure, limits, invalid receipts, tamper ------------------

    def test_partial_failure_preserves_summary_and_details_with_failed_exit(self) -> None:
        cases = [
            {"ok": False, "partial_failure": True},
            {"ok": True, "partial_failures": [{"section": "mr_diffs", "error": "gitlab timeout"}]},
        ]
        for idx, overrides in enumerate(cases):
            with self.subTest(overrides=overrides):
                job_id = _new_job_id(idx)
                stdout = self.worker_json(**overrides)
                self.publish_result(job_id, stdout)
                rc, body, _ = self.call_main(
                    ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42"]
                )
                self.assertEqual(rc, 1)
                self.assertFalse(body["ok"])
                self.assertTrue(body["mac_verified"])
                self.assertTrue(body["partial_failure"])
                self.assertFalse(body["limit_exceeded"])
                self.assertEqual(body["summary"], {"epic": "LEL-42", "subtasks": 3, "linked_mrs": 1})
                self.assertIn("mr_diffs", body["details"])
                self.assertEqual(body["error"]["code"], "epic_partial_failure")
                self.assertEqual(body["classification"]["outcome"], "partial_failure")
                kinds = [action["kind"] for action in body["next_actions"]]
                self.assertEqual(kinds, ["read_result", "new_job"])
                self.assertEqual(self.jobs_count(), 0)

    def test_limit_exceeded_for_transport_flag_worker_flag_and_oversized_stdout(self) -> None:
        # 1. Transport-level truncation flag on a verified success envelope.
        truncated_id = _new_job_id(10)
        self.publish_result(
            truncated_id,
            self.worker_json(),
            truncated=True,
        )
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", truncated_id, "--epic", "LEL-42"]
        )
        self.assertEqual(rc, 1)
        self.assertTrue(body["limit_exceeded"])
        self.assertEqual(body["error"]["code"], "epic_limit_exceeded")
        self.assertEqual(body["classification"]["outcome"], "truncated")

        # 2. Worker JSON reports a size/detail limit.
        worker_limit_id = _new_job_id(11)
        self.publish_result(
            worker_limit_id,
            self.worker_json(limit_exceeded=True),
        )
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", worker_limit_id, "--epic", "LEL-42"]
        )
        self.assertEqual(rc, 1)
        self.assertTrue(body["limit_exceeded"])
        self.assertEqual(body["error"]["code"], "epic_limit_exceeded")
        self.assertEqual(body["classification"]["outcome"], "limit_exceeded")
        self.assertIn("summary", body)
        self.assertIsNotNone(body["summary"])

        # 3. Stdout larger than the configured max_output_bytes bound.
        oversize_id = _new_job_id(12)
        oversized = json.dumps(
            {
                "ok": True,
                "summary": {"epic": "LEL-42"},
                "details": {"blob": "x" * 400},
            },
            separators=(",", ":"),
        )
        self.publish_result(oversize_id, oversized)
        rc, body, _ = self.call_main(
            [
                "--config", str(self.cfg_path), "--job-id", oversize_id,
                "--epic", "LEL-42", "--max-output", "128",
            ]
        )
        self.assertEqual(rc, 1)
        self.assertTrue(body["limit_exceeded"])
        self.assertEqual(body["max_output_bytes"], 128)
        self.assertGreater(body["stdout_bytes"], 128)
        self.assertIsNone(body["summary"])
        self.assertEqual(body["error"]["code"], "epic_limit_exceeded")
        self.assertEqual(body["classification"]["outcome"], "limit_exceeded")
        self.assertEqual(self.jobs_count(), 0)

    def test_unrelated_unknown_status_with_partial_looking_body_is_never_trusted(self) -> None:
        cases = [
            (
                "mystery",
                6,
                {"partial_failures": [{"section": "mr_diffs", "error": "gitlab timeout"}]},
            ),
            ("mystery", 0, {"ok": True}),
        ]
        for idx, (status, exit_code, overrides) in enumerate(cases):
            with self.subTest(status=status, exit_code=exit_code, overrides=overrides):
                job_id = _new_job_id(40 + idx)
                self.publish_result(
                    job_id,
                    self.worker_json(**overrides),
                    status=status,
                    exit_code=exit_code,
                )
                rc, body, _ = self.call_main(
                    ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42"]
                )
                self.assertEqual(rc, 3)
                self.assertFalse(body["ok"])
                self.assertTrue(body["mac_verified"])
                self.assertEqual(body["job_id"], job_id)
                self.assertFalse(body["partial_failure"])
                self.assertFalse(body["limit_exceeded"])
                self.assertEqual(body["classification"]["outcome"], "unknown_status")
                self.assertEqual(body["error"]["code"], "worker_status_unknown")
                self.assertEqual(self.jobs_count(), 0)

    def test_invalid_worker_json_is_not_success(self) -> None:
        job_id = _new_job_id(20)
        self.publish_result(job_id, "not-json")
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42"]
        )
        self.assertEqual(rc, 1)
        self.assertFalse(body["ok"])
        self.assertTrue(body["mac_verified"])
        self.assertEqual(body["error"]["code"], "epic_invalid_result")
        self.assertEqual(body["classification"]["outcome"], "unknown_receipt")
        self.assertEqual(self.jobs_count(), 0)

    def test_tampered_result_envelope_is_refused_without_resubmission(self) -> None:
        job_id = _new_job_id(30)
        payload = bridge.build_result_payload(job_id, "completed", exit_code=0, stdout=self.worker_json())
        tampered = bytearray(bridge.seal(payload, self.key))
        tampered[-5] ^= 0x01
        (self.queue / "results" / f"{job_id}.json").write_bytes(bytes(tampered))

        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-42"]
        )
        self.assertEqual(rc, 5)
        self.assertFalse(body["ok"])
        self.assertFalse(body["mac_verified"])
        self.assertEqual(body["job_id"], job_id)
        self.assertFalse(body["resubmit_performed"])
        self.assertEqual(body["error"]["code"], "bridge_result_unverifiable")
        self.assertEqual(self.jobs_count(), 0)


if __name__ == "__main__":
    unittest.main()
