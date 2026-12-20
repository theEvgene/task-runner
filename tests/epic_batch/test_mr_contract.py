"""Offline contract tests for mr_reads against real local t-gitlab shapes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from epic_batch_lib.adapters import AdapterClient, AdapterResult  # noqa: E402
from epic_batch_lib.mr_reads import process_mr  # noqa: E402
from t_gitlab.core_read import read_diff  # noqa: E402

MR_URL = "https://gitlab.example/group/project/-/merge_requests/7"
SHA = "a" * 40
BASE_SHA = "b" * 40


class _FakeGitLab:
    """Minimal GitLabClient double for the real t-gitlab read_diff code."""

    def __init__(self, items: list[dict]) -> None:
        self.items = items

    def get(self, host: str, path: str) -> dict:
        return {
            "sha": SHA,
            "diff_refs": {
                "base_sha": BASE_SHA,
                "start_sha": BASE_SHA,
                "head_sha": SHA,
            },
        }

    def paginate(self, host: str, path: str) -> dict:
        if path.endswith("/versions"):
            return {
                "items": [
                    {
                        "id": 1,
                        "head_commit_sha": SHA,
                        "base_commit_sha": BASE_SHA,
                        "start_commit_sha": BASE_SHA,
                        "state": "collected",
                    }
                ],
                "completeness": {"comprehensive": True},
            }
        return {
            "items": self.items,
            "completeness": {"comprehensive": True},
        }


def _actual_diff(root: Path, items: list[dict], handle_prefix: str) -> tuple[dict, Path]:
    chunks_dir = root / "chunks"
    payload, code = read_diff(
        _FakeGitLab(items),
        mr_url=MR_URL,
        chunk_dir=str(chunks_dir),
        handle_prefix=handle_prefix,
    )
    if code != 0:
        raise AssertionError(payload)
    return payload, chunks_dir


def _actual_items() -> list[dict]:
    return [
        {
            "old_path": "api/openapi.yaml",
            "new_path": "api/openapi.yaml",
            "new_file": True,
            "diff": "+openapi: 3.0.0\n+paths:\n+  /loans: {}",
        },
        {
            "old_path": "src/model/Loan.java",
            "new_path": "src/model/Loan.java",
            "diff": "+class LoanDto {}\n+" + ("x" * 20000),
        },
        {
            "old_path": "src/dto/Claim.java",
            "new_path": "src/model/Claim.java",
            "renamed_file": True,
            "diff": "+plain rename body",
        },
        {
            "old_path": "README.md",
            "new_path": "README.md",
            "diff": "+docs only",
        },
    ]


class _LiveReadChunkClient(AdapterClient):
    """Real local t-gitlab read-chunk, with the diff response captured offline."""

    def __init__(self, payload: dict, root: Path, chunks_dir: Path) -> None:
        env = dict(os.environ)
        env["T_GITLAB_LOG_FILE"] = str(root / "t-gitlab-log.jsonl")
        super().__init__(
            repo_root=REPO_ROOT,
            timeout=30,
            chunk_dir=str(chunks_dir),
            env=env,
        )
        self.diff_payload = payload
        self.calls: list[list[str]] = []

    def gitlab(self, args: list[str]) -> AdapterResult:
        self.calls.append(list(args))
        if args and args[0] == "diff":
            return AdapterResult(
                exit_code=0,
                timed_out=False,
                payload=self.diff_payload,
                stderr="",
            )
        return super().gitlab(args)


def _process_mr(
    client: object,
    *,
    max_diff_chunks: int = 20,
    max_files: int = 50,
) -> tuple[dict, dict, list[dict], list[dict], dict]:
    files: dict = {}
    failures: list[dict] = []
    truncations: list[dict] = []
    counter: dict = {"files_omitted": 0}
    entry = process_mr(
        client,  # type: ignore[arg-type]
        MR_URL,
        max_diff_chunks=max_diff_chunks,
        max_files=max_files,
        files_details=files,
        failures=failures,
        truncations=truncations,
        counter=counter,
    )
    return entry, files, failures, truncations, counter


class MrContractTests(unittest.TestCase):
    def test_local_t_gitlab_accepts_diff_command_shape_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "t-gitlab.py"),
                    "diff",
                    "--url",
                    MR_URL,
                    "--mode",
                    "lenovo-local",
                    "--chunk-dir",
                    str(root / "chunks"),
                    "--state-dir",
                    str(root / "state"),
                    "--log-file",
                    str(root / "log.jsonl"),
                    "--plan",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["planned"])
            self.assertEqual(payload["command"], "diff")

    def test_real_chunk_shape_reassembles_chunked_dto_and_usable_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload, chunks_dir = _actual_diff(root, _actual_items(), "contract1")
            total_chunks = payload["chunks"]["total_chunks"]
            self.assertGreaterEqual(total_chunks, 3)

            client = _LiveReadChunkClient(payload, root, chunks_dir)
            entry, files, failures, truncations, _ = _process_mr(client)

            self.assertTrue(entry["ok"], entry)
            self.assertEqual(failures, [])
            self.assertEqual(truncations, [])
            self.assertEqual(entry["sha"], SHA)
            address = entry["diff_address"]
            self.assertEqual(address["handle"], payload["chunks"]["handle"])
            self.assertEqual(address["total_chunks"], total_chunks)
            self.assertEqual(address["read_chunks"], total_chunks)
            self.assertEqual(Path(address["chunk_dir"]).resolve(), chunks_dir.resolve())
            read_chunk_calls = [call for call in client.calls if call[0] == "read-chunk"]
            self.assertEqual(len(read_chunk_calls), total_chunks)

            openapi_key = f"{MR_URL}#api/openapi.yaml"
            loan_key = f"{MR_URL}#src/model/Loan.java"
            claim_key = f"{MR_URL}#src/model/Claim.java"
            self.assertIn(openapi_key, files)
            self.assertIn(loan_key, files)
            self.assertIn(claim_key, files)
            self.assertNotIn(f"{MR_URL}#README.md", files)
            self.assertTrue(files[openapi_key]["openapi"])
            self.assertIn("openapi: 3.0.0", files[openapi_key]["excerpt"])

            # Real t-gitlab split the oversized DTO diff into chunked_part
            # records; the small first part alone must not look complete.
            loan = files[loan_key]
            self.assertTrue(loan["dto"])
            self.assertIn("class LoanDto", loan["excerpt"])
            self.assertIn("xxxxxxxx", loan["excerpt"])
            self.assertTrue(loan.get("excerpt_truncated"))
            self.assertEqual(
                Path(loan["address"]["chunk_dir"]).resolve(), chunks_dir.resolve()
            )

            # A DTO renamed to a neutral path is still detected via old_path.
            claim = files[claim_key]
            self.assertTrue(claim["dto"])
            self.assertEqual(claim["old_path"], "src/dto/Claim.java")
            self.assertEqual(claim["change"], "renamed")

            # The emitted chunk_dir must be directly usable with the real CLI.
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "t-gitlab.py"),
                    "read-chunk",
                    "--handle",
                    address["handle"],
                    "--chunk",
                    "1",
                    "--mode",
                    "lenovo-local",
                    "--chunk-dir",
                    address["chunk_dir"],
                    "--state-dir",
                    str(root / "state"),
                    "--log-file",
                    str(root / "direct-log.jsonl"),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            chunk = json.loads(proc.stdout)
            self.assertEqual(chunk["schema"], "t-gitlab/1")
            self.assertTrue(chunk["ok"])
            self.assertEqual(chunk["command"], "read-chunk")
            self.assertEqual(chunk["handle"], address["handle"])
            self.assertEqual(chunk["kind"], "diff")
            self.assertEqual(chunk["chunk"], 1)
            self.assertEqual(chunk["total_chunks"], total_chunks)
            self.assertIsInstance(chunk["data"], list)
            self.assertEqual(chunk["metadata"]["mr_url"], MR_URL)
            self.assertEqual(chunk["metadata"]["sha"], SHA)
            self.assertTrue(chunk["metadata"]["pinned"])

    def test_partial_chunk_limit_marks_split_file_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload, chunks_dir = _actual_diff(root, _actual_items(), "contract2")
            self.assertGreater(payload["chunks"]["total_chunks"], 1)
            client = _LiveReadChunkClient(payload, root, chunks_dir)
            entry, files, failures, truncations, _ = _process_mr(
                client, max_diff_chunks=1
            )
            self.assertFalse(entry["ok"])
            self.assertEqual(failures, [])
            self.assertEqual(entry["diff_address"]["read_chunks"], 1)
            self.assertIn(
                "max_diff_chunks_exceeded",
                {item["reason"] for item in truncations},
            )
            loan = files[f"{MR_URL}#src/model/Loan.java"]
            self.assertTrue(loan["dto"])
            self.assertIn("class LoanDto", loan["excerpt"])
            self.assertTrue(loan.get("excerpt_truncated"))

    def test_stale_chunk_identity_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload, chunks_dir = _actual_diff(root, _actual_items(), "contract3")
            stale_payload = dict(payload)
            stale_payload["sha"] = "c" * 40
            client = _LiveReadChunkClient(stale_payload, root, chunks_dir)
            entry, files, failures, truncations, _ = _process_mr(client)
            self.assertFalse(entry["ok"])
            self.assertEqual(files, {})
            self.assertEqual(truncations, [])
            self.assertEqual(entry["diff_address"]["read_chunks"], 0)
            self.assertEqual(entry["error"]["code"], "chunk_identity_mismatch")
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["stage"], "t-gitlab.read-chunk")
            self.assertEqual(failures[0]["code"], "chunk_identity_mismatch")
            self.assertEqual(failures[0]["target"], f"{MR_URL}#chunk=1")

    def test_secret_at_excerpt_clip_boundary_is_redacted_before_clip(self) -> None:
        class _StubClient:
            def __init__(self, diff_payload: dict, chunk_payload: dict) -> None:
                self.diff_payload = diff_payload
                self.chunk_payload = chunk_payload

            def gitlab(self, args: list[str]) -> AdapterResult:
                if args and args[0] == "diff":
                    return AdapterResult(0, False, self.diff_payload, "")
                return AdapterResult(0, False, self.chunk_payload, "")

        with tempfile.TemporaryDirectory() as tmp:
            handle = "diff-secret1"
            diff_payload = {
                "schema": "t-gitlab/1",
                "ok": True,
                "command": "diff",
                "mr_url": MR_URL,
                "sha": SHA,
                "summary": {
                    "total_files": 1,
                    "total_added_lines": 2,
                    "total_removed_lines": 0,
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
                    "total_chunks": 1,
                    "chunk_bytes": 16000,
                    "chunk_dir": str(Path(tmp) / "chunks" / handle),
                },
            }
            # Place a token so a clip-before-redact would cut it to an
            # unmatched prefix beginning with "glpat-".
            secret_diff = "+" + ("a" * 1188) + "\nglpat-secret123456"
            chunk_payload = {
                "schema": "t-gitlab/1",
                "ok": True,
                "command": "read-chunk",
                "handle": handle,
                "kind": "diff",
                "chunk": 1,
                "total_chunks": 1,
                "has_more": False,
                "next_chunk": None,
                "data": [
                    {
                        "old_path": "api/openapi.yaml",
                        "new_path": "api/openapi.yaml",
                        "diff": secret_diff,
                    }
                ],
                "metadata": {
                    "mr_url": MR_URL,
                    "sha": SHA,
                    "pinned": True,
                    "diff_refs": {
                        "base_sha": BASE_SHA,
                        "start_sha": BASE_SHA,
                        "head_sha": SHA,
                    },
                },
            }
            entry, files, failures, truncations, _ = _process_mr(
                _StubClient(diff_payload, chunk_payload)
            )
            self.assertTrue(entry["ok"], entry)
            self.assertEqual(failures, [])
            self.assertEqual(truncations, [])
            file_entry = files[f"{MR_URL}#api/openapi.yaml"]
            self.assertNotIn("glpat", json.dumps(file_entry))
            self.assertIn("<redact", file_entry["excerpt"])
            self.assertTrue(file_entry.get("excerpt_truncated"))


if __name__ == "__main__":
    unittest.main()
