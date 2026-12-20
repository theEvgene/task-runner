"""Offline contract integration for real ``epic_batch`` output over signed results.

The Lenovo batch worker is exercised with fake local t-jira/t-gitlab CLI
fixtures. Its actual bounded JSON/exit code is then sealed as a signed lane
result and consumed by ``epic_read``. No live queue, Lenovo host, Jira/GitLab
session, or real worker process is touched.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import epic_read  # noqa: E402
from epic_batch_lib.cli import main as epic_batch_main  # noqa: E402
from t_lan import TARGETS_CONFIG_SCHEMA  # noqa: E402
from t_lan._foundation import bridge  # noqa: E402

FAKE_CLI = REPO_ROOT / "tests" / "epic_batch" / "fake_cli.py"
MR7 = "https://gitlab.example/group/project/-/merge_requests/7"
MR8 = "https://gitlab.example/group/project/-/merge_requests/8"
SHA = "a" * 40


def _ok(payload: dict) -> dict:
    return {"exit": 0, "stdout": payload}


def _err(code: int, payload: dict, stderr: str = "") -> dict:
    return {"exit": code, "stdout": payload, "stderr": stderr}


def _fields(summary: str = "Epic title", subtasks: list[dict] | None = None) -> dict:
    return {
        "key": "LEL-100",
        "requested": ["summary", "status", "assignee", "flagged", "parent", "subtasks"],
        "fields": {
            "summary": {"state": "value", "value": summary},
            "status": {"state": "value", "value": {"name": "In Progress", "id": "3"}},
            "assignee": {"state": "value", "value": {"login": "dev", "displayName": "Dev"}},
            "flagged": {"state": "value", "value": False},
            "parent": {"state": "empty", "value": None},
            "subtasks": {"state": "value", "value": subtasks or []},
        },
        "completeness": {"comprehensive": True},
    }


def _extract(description: str, comments: list[dict] | None = None) -> dict:
    return {
        "schema": "jira-protocol-result/2",
        "issue": {
            "key": "LEL-100",
            "resource": {
                "fields": {
                    "summary": "Epic title",
                    "status": {"name": "In Progress"},
                    "description": description,
                    "assignee": {"displayName": "Dev"},
                    "parent": None,
                }
            },
            "comments": comments or [],
            "issueLinks": [],
        },
        "completeness": {
            "comprehensive": True,
            "categories": {
                "coreFields": {"status": "complete"},
                "comments": {"status": "complete"},
            },
        },
    }


def _diff(handle: str, total_chunks: int, files: int = 4) -> dict:
    return {
        "schema": "t-gitlab/1",
        "ok": True,
        "command": "diff",
        "mr_url": MR7,
        "sha": SHA,
        "summary": {
            "total_files": files,
            "total_added_lines": 10,
            "total_removed_lines": 2,
            "collapsed_count": 0,
        },
        "completeness": {
            "comprehensive": True,
            "pinned": True,
            "revision_changed": False,
            "server_limits_hit": False,
        },
        "chunks": {
            "handle": handle,
            "total_chunks": total_chunks,
            "chunk_bytes": 16000,
            "chunk_dir": "C:/fixture/chunks/" + handle,
        },
    }


def _chunk(handle: str, chunk: int, total: int, data: list[dict]) -> dict:
    return _ok(
        {
            "schema": "t-gitlab/1",
            "ok": True,
            "command": "read-chunk",
            "handle": handle,
            "kind": "diff",
            "chunk": chunk,
            "total_chunks": total,
            "has_more": chunk < total,
            "next_chunk": chunk + 1 if chunk < total else None,
            "data": data,
        }
    )


def _base_fixture() -> dict:
    return {
        "jira": {
            "read-fields:LEL-100": _ok(
                _fields(
                    subtasks=[
                        {"key": "LEL-101", "summary": "Sub one", "status": "To Do"},
                        {"key": "LEL-102", "summary": "Sub two", "status": "Done"},
                    ]
                )
            ),
            "read-fields:LEL-101": _ok(_fields("Sub one")),
            "read-fields:LEL-102": _ok(_fields("Sub two")),
            "extract:LEL-100": _ok(
                _extract("Epic body " + MR7, [{"body": "see " + MR7}])
            ),
            "extract:LEL-101": _ok(_extract("Subtask linked " + MR8)),
            "extract:LEL-102": _ok(_extract("Subtask with no MR")),
        },
        "gitlab": {
            f"diff:{MR7}": _ok(_diff("diff-abc12345", 2)),
            f"diff:{MR8}": _ok(_diff("diff-def67890", 1)),
            "read-chunk:diff-abc12345:1": _chunk(
                "diff-abc12345",
                1,
                2,
                [
                    {
                        "old_path": "api/openapi.yaml",
                        "new_path": "api/openapi.yaml",
                        "new_file": True,
                        "diff": "+openapi: 3.0.0\n+paths:\n+  /loans: {}",
                    },
                    {
                        "old_path": "src/main/java/LoanDto.java",
                        "new_path": "src/main/java/LoanDto.java",
                        "diff": "+public class LoanDto { private String id; }",
                    },
                    {
                        "old_path": "README.md",
                        "new_path": "README.md",
                        "diff": "+docs only",
                    },
                ],
            ),
            "read-chunk:diff-abc12345:2": _chunk(
                "diff-abc12345",
                2,
                2,
                [
                    {
                        "old_path": "src/adapters/loan_dto_mapper.py",
                        "new_path": "src/adapters/loan_dto_mapper.py",
                        "diff": "+def map_dto():\n+    return {}",
                    },
                    {
                        "old_path": "tests/test_unrelated.py",
                        "new_path": "tests/test_unrelated.py",
                        "diff": "+assert True",
                    },
                ],
            ),
            "read-chunk:diff-def67890:1": _chunk(
                "diff-def67890",
                1,
                1,
                [
                    {
                        "old_path": "spec/swagger.json",
                        "new_path": "spec/swagger.json",
                        "diff": '+{\n+  "swagger": "2.0"\n+}',
                    }
                ],
            ),
        },
    }


class EpicBatchSignedResultContractTests(unittest.TestCase):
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
        self._batch_counter = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_real_batch(self, fixture: dict, argv: list[str] | None = None) -> tuple[int, str, dict]:
        self._batch_counter += 1
        work = self.root / f"batch-{self._batch_counter}"
        work.mkdir()
        data = copy.deepcopy(fixture)
        fixture_path = work / "fixture.json"
        fixture_path.write_text(
            json.dumps({**data, "call_log": str(work / "calls.jsonl")}),
            encoding="utf-8",
        )
        out = io.StringIO()
        code = epic_batch_main(
            argv or ["--epic", "LEL-100"],
            jira_argv=[sys.executable, str(FAKE_CLI), "jira", str(fixture_path)],
            gitlab_argv=[sys.executable, str(FAKE_CLI), "gitlab", str(fixture_path)],
            stdout=out,
            repo_root=REPO_ROOT,
        )
        raw = out.getvalue()
        self.assertEqual(raw.count("\n"), 1)
        return code, raw, json.loads(raw)

    def publish_worker_result(
        self,
        job_id: str,
        stdout: str,
        *,
        exit_code: int,
        status: str,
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
            timed_out=False,
            output_truncated=truncated,
        )
        # Mirror the extra terminal fields emitted by the Lenovo worker.
        payload["termination"] = "exit"
        payload["process_exit_code"] = exit_code
        bridge.publish(str(self.queue / "results"), job_id, bridge.seal(payload, self.key))

    def call_main(self, argv: list[str]) -> tuple[int, dict, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = epic_read.main(argv)
        raw = buf.getvalue()
        return rc, json.loads(raw), raw

    def jobs_count(self) -> int:
        return len(list((self.queue / "jobs").glob("*.json")))

    def _job_id(self, seed: str) -> str:
        return hashlib.sha256(f"epic-batch-contract-{seed}".encode()).hexdigest()[:32]

    # -- success -----------------------------------------------------------

    def test_real_success_output_is_verified_success_and_keeps_summary_details(self) -> None:
        batch_code, batch_raw, batch_payload = self.run_real_batch(_base_fixture())
        self.assertEqual(batch_code, 0, batch_payload)
        self.assertTrue(batch_payload["ok"])
        self.assertTrue(batch_payload["summary"]["complete"])
        self.assertFalse(batch_payload["summary"]["truncated"])

        job_id = self._job_id("success")
        self.publish_worker_result(
            job_id, batch_raw, exit_code=batch_code, status="ok"
        )
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-100"]
        )

        self.assertEqual(rc, 0, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["mac_verified"])
        self.assertEqual(body["job_id"], job_id)
        self.assertEqual(body["classification"]["outcome"], "success")
        self.assertFalse(body["partial_failure"])
        self.assertFalse(body["limit_exceeded"])
        self.assertEqual(body["summary"], batch_payload["summary"])
        self.assertEqual(body["details"], batch_payload["details"])
        self.assertEqual(body["worker_meta"]["schema"], "epic-batch/1")
        self.assertTrue(body["worker_meta"]["ok"])
        self.assertEqual(body["next_actions"], [])
        self.assertEqual(self.jobs_count(), 0)

    # -- partial failure with incomplete exit ---------------------------------

    def test_real_partial_failure_incomplete_exit_is_partial_with_details(self) -> None:
        fixture = _base_fixture()
        fixture["gitlab"][f"diff:{MR8}"] = _err(
            1,
            {
                "schema": "t-gitlab/1",
                "ok": False,
                "exit_code": 1,
                "error": {
                    "code": "mr_unavailable",
                    "message": "MR gone",
                    "hint": "check URL",
                },
            },
        )
        batch_code, batch_raw, batch_payload = self.run_real_batch(fixture)
        self.assertEqual(batch_code, 6, batch_payload)
        self.assertFalse(batch_payload["ok"])
        self.assertEqual(batch_payload["summary"]["partial_failures"], 1)
        self.assertFalse(batch_payload["summary"]["complete"])
        self.assertFalse(batch_payload["summary"]["truncated"])

        job_id = self._job_id("partial")
        self.publish_worker_result(
            job_id, batch_raw, exit_code=batch_code, status="error"
        )
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-100"]
        )

        self.assertEqual(rc, 1, body)
        self.assertFalse(body["ok"])
        self.assertTrue(body["mac_verified"])
        self.assertEqual(body["classification"]["outcome"], "partial_failure")
        self.assertEqual(body["error"]["code"], "epic_partial_failure")
        self.assertTrue(body["partial_failure"])
        self.assertFalse(body["limit_exceeded"])
        self.assertEqual(body["summary"], batch_payload["summary"])
        self.assertEqual(body["details"], batch_payload["details"])
        self.assertEqual(
            body["details"]["mrs"][MR8]["error"]["code"], "mr_unavailable"
        )
        self.assertTrue(body["details"]["mrs"][MR7]["ok"])
        self.assertIn(f"{MR7}#api/openapi.yaml", body["details"]["files"])
        self.assertEqual(body["worker_meta"]["schema"], "epic-batch/1")
        self.assertEqual(body["worker_meta"]["failures"], batch_payload["failures"])
        self.assertEqual(self.jobs_count(), 0)

    # -- bounded output overflow with incomplete exit -------------------------

    def test_real_overflow_incomplete_exit_is_limit_with_addressable_details(self) -> None:
        fixture = _base_fixture()
        fixture["gitlab"]["read-chunk:diff-abc12345:1"]["stdout"]["data"][0]["diff"] = (
            "+" + ("long-line-" * 600)
        )
        batch_code, batch_raw, batch_payload = self.run_real_batch(
            fixture, ["--epic", "LEL-100", "--max-bytes", "1800"]
        )
        self.assertEqual(batch_code, 6, batch_payload)
        self.assertLessEqual(len(batch_raw.encode("utf-8")), 1800)
        self.assertFalse(batch_payload["ok"])
        self.assertTrue(batch_payload["summary"]["truncated"])
        reasons = {item["reason"] for item in batch_payload["truncations"]}
        self.assertIn("byte_budget_exceeded", reasons)
        self.assertEqual(
            batch_payload["details"]["mrs"][MR7]["diff_address"]["handle"],
            "diff-abc12345",
        )

        job_id = self._job_id("overflow")
        self.publish_worker_result(
            job_id, batch_raw, exit_code=batch_code, status="error"
        )
        rc, body, _ = self.call_main(
            ["--config", str(self.cfg_path), "--job-id", job_id, "--epic", "LEL-100"]
        )

        self.assertEqual(rc, 1, body)
        self.assertFalse(body["ok"])
        self.assertTrue(body["mac_verified"])
        self.assertEqual(body["classification"]["outcome"], "limit_exceeded")
        self.assertEqual(body["error"]["code"], "epic_limit_exceeded")
        self.assertTrue(body["limit_exceeded"])
        self.assertEqual(body["summary"], batch_payload["summary"])
        self.assertEqual(body["details"], batch_payload["details"])
        self.assertEqual(
            body["details"]["mrs"][MR7]["diff_address"]["handle"],
            "diff-abc12345",
        )
        self.assertEqual(body["worker_meta"]["schema"], "epic-batch/1")
        self.assertEqual(
            body["worker_meta"]["truncations"], batch_payload["truncations"]
        )
        self.assertEqual(self.jobs_count(), 0)

    # -- tiny resume read limit on the same signed exit 6 overflow fixture ----

    def test_real_overflow_exit6_resume_tiny_max_output_is_limit_without_details(self) -> None:
        fixture = _base_fixture()
        fixture["gitlab"]["read-chunk:diff-abc12345:1"]["stdout"]["data"][0]["diff"] = (
            "+" + ("long-line-" * 600)
        )
        batch_code, batch_raw, batch_payload = self.run_real_batch(
            fixture, ["--epic", "LEL-100", "--max-bytes", "1800"]
        )
        self.assertEqual(batch_code, 6, batch_payload)
        job_id = self._job_id("overflow-resume-tiny")
        self.publish_worker_result(
            job_id, batch_raw, exit_code=batch_code, status="error"
        )
        rc, body, raw = self.call_main(
            [
                "--config", str(self.cfg_path), "--job-id", job_id,
                "--epic", "LEL-100", "--max-output", "128",
            ]
        )

        self.assertEqual(rc, 1, body)
        self.assertFalse(body["ok"])
        self.assertTrue(body["mac_verified"])
        self.assertTrue(body["resumed"])
        self.assertEqual(body["classification"]["outcome"], "limit_exceeded")
        self.assertEqual(body["error"]["code"], "epic_limit_exceeded")
        self.assertTrue(body["limit_exceeded"])
        self.assertFalse(body["partial_failure"])
        self.assertIsNone(body["summary"])
        self.assertIsNone(body["details"])
        self.assertIsNone(body.get("worker_meta"))
        self.assertNotIn("long-line-", raw)
        self.assertGreater(body["stdout_bytes"], 128)
        self.assertEqual(body["max_output_bytes"], 128)
        self.assertEqual(self.jobs_count(), 0)


if __name__ == "__main__":
    unittest.main()
