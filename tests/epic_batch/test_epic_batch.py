"""Offline fixture tests for the bounded epic batch reader."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from epic_batch_lib.cli import main  # noqa: E402

FAKE_CLI = TESTS_DIR / "fake_cli.py"
MR7 = "https://gitlab.example/group/project/-/merge_requests/7"
MR8 = "https://gitlab.example/group/project/-/merge_requests/8"
MR9 = "https://gitlab.example/group/project/-/merge_requests/9"
SHA = "a" * 40
JIRA_ID = "123e4567-e89b-42d3-a456-426614174000"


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


def _base_fixture(call_log: Path) -> dict:
    return {
        "call_log": str(call_log),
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


class EpicBatchFixtureTests(unittest.TestCase):
    def _run(self, fixture: dict, argv: list[str] | None = None) -> tuple[int, str, dict, list[dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture_path = root / "fixture.json"
            call_log = root / "calls.jsonl"
            fixture = dict(fixture)
            fixture["call_log"] = str(call_log)
            fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
            out = io.StringIO()
            code = main(
                argv or ["--epic", "LEL-100"],
                jira_argv=[sys.executable, str(FAKE_CLI), "jira", str(fixture_path)],
                gitlab_argv=[sys.executable, str(FAKE_CLI), "gitlab", str(fixture_path)],
                stdout=out,
                repo_root=REPO_ROOT,
            )
            raw = out.getvalue()
            calls = []
            if call_log.exists():
                calls = [
                    json.loads(line)
                    for line in call_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
            return code, raw, json.loads(raw), calls

    def test_happy_path_epic_subtasks_and_openapi_dto_diffs(self) -> None:
        fixture = _base_fixture(Path("unused"))
        code, raw, payload, calls = self._run(fixture)
        self.assertEqual(code, 0, payload)
        self.assertEqual(raw.count("\n"), 1)
        self.assertEqual(payload["schema"], "epic-batch/1")
        self.assertTrue(payload["ok"])
        summary = payload["summary"]
        self.assertEqual(summary["subtask_count"], 2)
        self.assertEqual(summary["subtasks_read"], 2)
        self.assertEqual(summary["mr_count"], 2)
        self.assertEqual(summary["mrs_read"], 2)
        self.assertEqual(summary["openapi_dto_files"], 4)
        details = payload["details"]
        self.assertEqual(details["epic"]["key"], "LEL-100")
        self.assertEqual(details["epic"]["summary"], "Epic title")
        self.assertIn("Epic body", details["epic"]["description_excerpt"])
        self.assertEqual(set(details["subtasks"]), {"LEL-101", "LEL-102"})
        self.assertEqual(details["subtasks"]["LEL-101"]["summary"], "Sub one")
        self.assertEqual(set(details["mrs"]), {MR7, MR8})
        self.assertEqual(details["mrs"][MR7]["diff_address"]["handle"], "diff-abc12345")
        self.assertEqual(details["mrs"][MR7]["diff_address"]["read_chunks"], 2)
        files = details["files"]
        self.assertIn(f"{MR7}#api/openapi.yaml", files)
        self.assertIn(f"{MR7}#src/main/java/LoanDto.java", files)
        self.assertIn(f"{MR7}#src/adapters/loan_dto_mapper.py", files)
        self.assertIn(f"{MR8}#spec/swagger.json", files)
        self.assertTrue(files[f"{MR7}#api/openapi.yaml"]["openapi"])
        self.assertTrue(files[f"{MR7}#src/main/java/LoanDto.java"]["dto"])
        self.assertIn("openapi: 3.0.0", files[f"{MR7}#api/openapi.yaml"]["excerpt"])
        self.assertEqual(
            files[f"{MR7}#api/openapi.yaml"]["address"]["handle"], "diff-abc12345"
        )
        actions = payload["next_actions"]
        self.assertTrue(any("t-gitlab read-chunk --handle diff-abc12345" in a["command"] for a in actions))
        self.assertTrue(any("t-gitlab read-chunk --handle diff-def67890" in a["command"] for a in actions))
        self.assertTrue(all("--mode" in c["args"] and "lenovo-local" in c["args"] for c in calls))
        self.assertTrue(all("bridge" not in c["args"] for c in calls))
        jira_calls = [c for c in calls if c["tool"] == "jira"]
        gitlab_calls = [c for c in calls if c["tool"] == "gitlab"]
        self.assertEqual(len(jira_calls), 6)
        self.assertEqual(len(gitlab_calls), 5)

    def test_partial_failure_and_secret_redaction(self) -> None:
        fixture = _base_fixture(Path("unused"))
        fixture["gitlab"][f"diff:{MR8}"] = _err(
            1,
            {
                "schema": "t-gitlab/1",
                "ok": False,
                "exit_code": 1,
                "error": {
                    "code": "mr_unavailable",
                    "message": "MR gone glpat-abcdef123456",
                    "hint": "check URL glpat-abcdef123456",
                },
            },
        )
        fixture["gitlab"]["read-chunk:diff-abc12345:1"]["stdout"]["data"][0]["diff"] += (
            "\n+token=glpat-secret123456"
        )
        code, raw, payload, _ = self._run(fixture)
        self.assertEqual(code, 6, payload)
        self.assertFalse(payload["ok"])
        self.assertNotIn("glpat-abcdef123456", raw)
        self.assertNotIn("glpat-secret123456", raw)
        self.assertIn("<redacted-token>", raw)
        self.assertEqual(payload["summary"]["partial_failures"], 1)
        self.assertEqual(payload["summary"]["mrs_read"], 1)
        failure = payload["failures"][0]
        self.assertEqual(failure["stage"], "t-gitlab.diff")
        self.assertEqual(failure["target"], MR8)
        self.assertEqual(failure["code"], "mr_unavailable")
        self.assertTrue(payload["details"]["mrs"][MR7]["ok"])
        self.assertFalse(payload["details"]["mrs"][MR8]["ok"])
        self.assertEqual(payload["details"]["mrs"][MR8]["error"]["code"], "mr_unavailable")
        self.assertIn(f"{MR7}#src/main/java/LoanDto.java", payload["details"]["files"])

    def test_max_bytes_truncation_preserves_summary_and_addresses(self) -> None:
        fixture = _base_fixture(Path("unused"))
        fixture["gitlab"]["read-chunk:diff-abc12345:1"]["stdout"]["data"][0]["diff"] = (
            "+" + ("long-line-" * 600)
        )
        code, raw, payload, _ = self._run(fixture, ["--epic", "LEL-100", "--max-bytes", "1800"])
        self.assertLessEqual(len(raw.encode("utf-8")), 1800)
        self.assertEqual(code, 6, payload)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["summary"]["truncated"])
        self.assertEqual(payload["summary"]["subtask_count"], 2)
        self.assertEqual(payload["summary"]["mr_count"], 2)
        self.assertEqual(payload["summary"]["openapi_dto_files"], 4)
        reasons = [item["reason"] for item in payload["truncations"]]
        self.assertIn("byte_budget_exceeded", reasons)
        self.assertIn("openapi_dto_files", payload["summary"])
        self.assertEqual(
            payload["details"]["mrs"][MR7]["diff_address"]["handle"], "diff-abc12345"
        )
        files = payload["details"].get("files") or {}
        self.assertTrue(
            not files or all("long-line-long-line" not in (f.get("excerpt") or "") for f in files.values())
        )

    def test_minimum_bytes_budget_keeps_keyed_mr_addresses(self) -> None:
        fixture = _base_fixture(Path("unused"))
        code, raw, payload, _ = self._run(
            fixture, ["--epic", "LEL-100", "--max-bytes", "1024"]
        )
        self.assertLessEqual(len(raw.encode("utf-8")), 1024)
        self.assertEqual(code, 6, payload)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["summary"]["truncated"])
        self.assertEqual(payload["summary"]["mr_count"], 2)
        self.assertEqual(
            payload["details"]["mrs"][MR7]["diff_address"]["handle"], "diff-abc12345"
        )

    def test_bridge_fetch_timeout_is_same_job_only_and_not_retried(self) -> None:
        fixture = _base_fixture(Path("unused"))
        job_id = "a" * 32
        fixture["gitlab"][f"diff:{MR7}"] = _err(
            3,
            {
                "schema": "t-gitlab/1",
                "ok": False,
                "exit_code": 3,
                "error": {
                    "code": "bridge_fetch_timeout",
                    "message": "Timed out waiting for job " + job_id,
                    "hint": "Run t-gitlab resume --op-id op-xyz",
                    "details": {
                        "op_id": "op-xyz",
                        "job_id": job_id,
                        "lan_job_status": {"outcome": "unknown", "jobId": job_id},
                    },
                },
            },
        )
        code, raw, payload, calls = self._run(fixture)
        self.assertEqual(code, 3, payload)
        json.loads(raw)
        self.assertFalse(payload["ok"])
        failure = payload["failures"][0]
        self.assertEqual(failure["code"], "bridge_fetch_timeout")
        self.assertEqual(failure["target"], MR7)
        self.assertTrue(failure["recovery"]["same_job_id_only"])
        self.assertFalse(failure["recovery"]["resubmit"])
        self.assertEqual(failure["recovery"]["job_id"], job_id)
        self.assertEqual(failure["recovery"]["action"], "resume_same_job")
        self.assertTrue(payload["recovery"]["same_job_id_only"])
        self.assertFalse(payload["recovery"]["resubmit"])
        self.assertEqual(payload["recovery"]["job_id"], job_id)
        self.assertTrue(payload["details"]["mrs"][MR8]["ok"])
        diff7_calls = [
            c for c in calls
            if c["tool"] == "gitlab" and c["args"][:3] == ["diff", "--url", MR7]
        ]
        self.assertEqual(len(diff7_calls), 1, "timeout must not be retried or resubmitted")

    def test_limits_subtasks_mrs_chunks_and_files_are_reported(self) -> None:
        fixture = _base_fixture(Path("unused"))
        fixture["jira"]["read-fields:LEL-100"] = _ok(
            _fields(
                subtasks=[
                    {"key": "LEL-101", "summary": "Sub one", "status": "To Do"},
                    {"key": "LEL-102", "summary": "Sub two", "status": "Done"},
                    {"key": "LEL-103", "summary": "Sub three", "status": "To Do"},
                ]
            )
        )
        fixture["jira"]["read-fields:LEL-103"] = _ok(_fields("Sub three"))
        fixture["jira"]["extract:LEL-103"] = _ok(_extract("no url"))
        fixture["jira"]["extract:LEL-100"] = _ok(
            _extract(f"{MR7} {MR8} {MR9}")
        )
        fixture["gitlab"][f"diff:{MR9}"] = _ok(_diff("diff-ghi13579", 1))
        fixture["gitlab"]["read-chunk:diff-ghi13579:1"] = _chunk(
            "diff-ghi13579", 1, 1, [{"old_path": "api/openapi.yaml", "new_path": "api/openapi.yaml", "diff": "+openapi: 3.0.0"}]
        )
        code, raw, payload, calls = self._run(
            fixture,
            [
                "--epic", "LEL-100",
                "--max-subtasks", "2",
                "--max-mrs", "2",
                "--max-diff-chunks", "1",
                "--max-files", "1",
            ],
        )
        self.assertEqual(code, 6, payload)
        self.assertFalse(payload["ok"])
        reasons = {item["reason"] for item in payload["truncations"]}
        self.assertIn("max_subtasks_exceeded", reasons)
        self.assertIn("max_mrs_exceeded", reasons)
        self.assertIn("max_diff_chunks_exceeded", reasons)
        self.assertIn("max_files_exceeded", reasons)
        summary = payload["summary"]
        self.assertEqual(summary["subtask_count"], 3)
        self.assertEqual(summary["subtasks_read"], 2)
        self.assertEqual(summary["mr_count"], 3)
        self.assertEqual(summary["mrs_selected"], 2)
        self.assertEqual(summary["openapi_dto_files"], 1)
        self.assertGreaterEqual(summary["openapi_dto_files_omitted"], 1)
        self.assertNotIn("LEL-103", payload["details"]["subtasks"])
        self.assertNotIn(MR9, payload["details"]["mrs"])
        self.assertEqual(payload["details"]["mrs"][MR7]["diff_address"]["total_chunks"], 2)
        self.assertEqual(payload["details"]["mrs"][MR7]["diff_address"]["read_chunks"], 1)
        self.assertFalse(
            any(
                c["tool"] == "gitlab" and MR9 in c["args"] for c in calls
            )
        )
        self.assertFalse(
            any(
                c["tool"] == "gitlab"
                and "diff-abc12345" in c["args"]
                and "2" in c["args"]
                for c in calls
            )
        )

    def test_stored_jira_extract_is_hydrated_and_addressable(self) -> None:
        fixture = _base_fixture(Path("unused"))
        fixture["jira"]["extract:LEL-100"] = _ok(
            {
                "ok": True,
                "stored": True,
                "id": JIRA_ID,
                "completeness": {"comprehensive": True},
            }
        )
        stored_text = json.dumps(_extract("Stored epic body " + MR7))
        fixture["jira"]["stored"] = {JIRA_ID: stored_text}
        code, raw, payload, calls = self._run(fixture)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        epic = payload["details"]["epic"]
        self.assertEqual(epic["extract_address"]["id"], JIRA_ID)
        self.assertIn("Stored epic body", epic["description_excerpt"])
        self.assertIn(MR7, payload["details"]["mrs"])
        self.assertTrue(
            any(f"t-jira read-chunk --id {JIRA_ID}" in a["command"] for a in payload["next_actions"])
        )
        chunk_calls = [
            c for c in calls
            if c["tool"] == "jira" and c["args"][:1] == ["read-chunk"]
        ]
        self.assertGreaterEqual(len(chunk_calls), 2)

    def test_invalid_arguments_emit_safe_json_and_entrypoint_contract(self) -> None:
        fixture = _base_fixture(Path("unused"))
        code, raw, payload, calls = self._run(
            fixture, ["--epic", "LEL-100", "--max-bytes", "10"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["schema"], "epic-batch/1")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertEqual(calls, [])
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "epic_batch.py"), "--epic", "bad"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 2)
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["schema"], "epic-batch/1")
        self.assertEqual(parsed["error"]["code"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
