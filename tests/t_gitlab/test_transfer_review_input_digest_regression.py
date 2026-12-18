"""Regression tests for transfer-review prepared and staged input digest binding."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from test_transfer_review_identity import IdentityAPI
from test_transfer_review_live import _comment, _meta, _reply
from transfer_review_fakes import MR_URL, SHA_A, cli, comment, write_snapshot
from t_gitlab.bridge_stage import _stage_text_file, build_lenovo_argv
from t_gitlab.models import EXIT_INVALID, EXIT_UNKNOWN_MUTATION, TGitlabError
from t_gitlab.state import StateStore, compute_op_request_digest, operation_matches_request
from t_gitlab.transfer_review_evidence import (
    prepare_bridge_transfer_params,
    stage_transfer_input_argv,
)
from t_gitlab.transfer_review_input import (
    prepare_bridge_transfer_input,
    snapshot_json,
)


def _cfg(root: Path) -> dict:
    return {
        "lenovo_python": "python",
        "lenovo_checkout": "R:/repo",
        "shared_dell_dir": str(root / "share"),
        "shared_lenovo_dir": "R:/share",
    }


def _bridge_cfg(root: Path) -> dict:
    share = root / "share"
    return {
        "lenovo_python": sys.executable,
        "lenovo_checkout": "C:/tools/task-runner",
        "shared_dell_dir": str(share),
        "shared_lenovo_dir": str(share).replace("\\", "/"),
    }


def _prepared_bridge_params(root: Path, source: str, op_id: str) -> tuple[dict, dict]:
    cfg = _bridge_cfg(root)
    if source == "file":
        snapshot = write_snapshot(root, [
            comment("C1", "First", 2, "approved"),
            comment("C2", "Second", 3, "approved"),
        ], name=f"{op_id}-snapshot.json")
        params = {"pr": 27, "repo": None, "plan": False, "apply": True, "url": None,
                  "input_file": str(snapshot), "expected_sha": None}
        return cfg, prepare_bridge_transfer_params(params, cfg=cfg, op_id=op_id)
    pages = [[
        _comment(101, line=2, body="First"),
        _reply(201, 101, "owner", "approved", "2026-12-15T10:00:00Z"),
        _comment(102, line=3, body="Second"),
        _reply(202, 102, "owner", "approved", "2026-12-15T10:01:00Z"),
    ]]
    responses = [json.dumps(_meta()), json.dumps(pages)]
    params = {"pr": 27, "repo": "org/svc", "plan": False, "apply": True, "url": None,
              "input_file": None, "expected_sha": None}
    with patch(
        "t_gitlab.transfer_review_input.subprocess.run",
        side_effect=[CompletedProcess([], 0, row.encode("utf-8"), b"") for row in responses],
    ) as run:
        prepared = prepare_bridge_transfer_params(params, cfg=cfg, op_id=op_id)
    assert run.call_count == 2
    return cfg, prepared


class TransferReviewInputDigestRegressionTests(unittest.TestCase):
    def test_preparation_returns_input_sha256_from_staged_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = {"pr": 27, "comments": []}
            expected = hashlib.sha256(snapshot_json(snapshot).encode("utf-8")).hexdigest()
            with patch("t_gitlab.transfer_review_input.load_review_input", return_value=snapshot):
                prepared = prepare_bridge_transfer_input({"pr": 27}, cfg=_cfg(root), op_id="op-prep-digest")
            staged = Path(prepared["input_file_dell"])
            self.assertTrue(prepared["input_file_prestaged"])
            self.assertEqual(prepared["input_sha256"], expected)
            self.assertEqual(hashlib.sha256(staged.read_bytes()).hexdigest(), expected)

    def test_preparation_digest_rejects_tampered_first_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = {"pr": 27, "comments": []}
            expected = hashlib.sha256(snapshot_json(snapshot).encode("utf-8")).hexdigest()
            original_stage = _stage_text_file

            def tampered_stage(*, content: str, prefix: str, cfg: dict, op_id: str, stage_name: str | None = None):
                dell_path, lenovo_path = original_stage(
                    content=content, prefix=prefix, cfg=cfg, op_id=op_id, stage_name=stage_name
                )
                dell_path.write_bytes(dell_path.read_bytes() + b" ")
                return dell_path, lenovo_path

            with patch("t_gitlab.transfer_review_input.load_review_input", return_value=snapshot), patch(
                "t_gitlab.bridge_stage._stage_text_file", side_effect=tampered_stage
            ):
                with self.assertRaises(TGitlabError) as ctx:
                    prepare_bridge_transfer_params(
                        {"pr": 27, "plan": True, "apply": False}, cfg=_cfg(root), op_id="op-first-read"
                    )
            self.assertEqual(ctx.exception.code, "transfer_input_digest_mismatch")
            self.assertEqual(ctx.exception.exit_code, EXIT_INVALID)
            self.assertEqual(ctx.exception.details.get("expected_sha256"), expected)
            self.assertNotEqual(ctx.exception.details.get("observed_sha256"), expected)

    def test_staging_verifies_staged_bytes_against_original_before_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            tampered = root / "staged-tampered.json"
            tampered.write_bytes(original.read_bytes() + b" ")

            def fake_stage(*, local_file: Path, cfg: dict, op_id: str):
                self.assertEqual(local_file, original)
                return tampered, "R:/share/tampered.json"

            with patch("t_gitlab.bridge_stage.stage_binary_file", side_effect=fake_stage):
                with self.assertRaises(TGitlabError) as ctx:
                    build_lenovo_argv(
                        "transfer-review",
                        {"pr": 27, "plan": True, "apply": False, "input_file": str(original)},
                        _cfg(root),
                        "op-tampered-stage",
                        staged_out=[],
                    )
            self.assertEqual(ctx.exception.code, "transfer_input_digest_mismatch")
            self.assertEqual(ctx.exception.details.get("expected_sha256"), hashlib.sha256(original.read_bytes()).hexdigest())
            self.assertFalse(tampered.exists())

    def test_prestaged_staging_requires_digest_and_rejects_changed_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            digest = hashlib.sha256(original.read_bytes()).hexdigest()
            base = {
                "input_file": "R:/share/staged.json",
                "input_file_prestaged": True,
                "input_file_dell": str(original),
            }
            with self.assertRaises(TGitlabError) as ctx:
                stage_transfer_input_argv(
                    base, cfg=_cfg(root), op_id="op-missing", stage_binary_file=lambda **_: None,
                    cleanup_staged_files=lambda _: None, staged_out=[],
                )
            self.assertEqual(ctx.exception.code, "transfer_input_digest_missing")

            original.write_bytes(original.read_bytes() + b" ")
            cleaned: list[Path] = []
            with self.assertRaises(TGitlabError) as ctx:
                stage_transfer_input_argv(
                    {**base, "input_sha256": digest}, cfg=_cfg(root), op_id="op-changed",
                    stage_binary_file=lambda **_: None, cleanup_staged_files=cleaned.extend, staged_out=[],
                )
            self.assertEqual(ctx.exception.code, "transfer_input_digest_mismatch")
            self.assertEqual(cleaned, [original])

    def test_bridge_request_identity_matches_distinct_dell_and_lenovo_stores(self) -> None:
        for source in ("file", "live"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                op_id = f"op-{source}"
                cfg, dell_params = _prepared_bridge_params(root, source, op_id)
                digest = compute_op_request_digest("transfer-review", dell_params)
                dell_store = StateStore(root / "dell-state")
                dell_store.upsert_operation(op_id, {
                    "command": "transfer-review", "mode": "bridge",
                    "params": dell_params, "request_digest": digest, "status": "unknown",
                })

                argv, _ = build_lenovo_argv(
                    "transfer-review", {**dell_params, "op_id": op_id}, cfg, op_id
                )
                lenovo_state = root / "lenovo-state"
                args = argv[4:] + [
                    "--state-dir", str(lenovo_state),
                    "--log-file", str(root / "lenovo.log.jsonl"),
                ]
                api = IdentityAPI(lines=["one", "two", "three"])
                api.fail_post_at = 2
                code, out = cli(args, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (source, out))
                self.assertEqual(api.post_attempts, 2, (source, out))
                self.assertEqual(len(api.discussions), 1, (source, out))

                lenovo_store = StateStore(lenovo_state)
                lenovo_record = lenovo_store.get_operation(op_id) or {}
                dell_record = dell_store.get_operation(op_id) or {}
                self.assertEqual(lenovo_record.get("status"), "unknown", source)
                self.assertEqual(lenovo_record.get("request_digest"), digest, source)
                self.assertEqual(len(lenovo_record.get("result", {}).get("rows", [])), 2, source)
                self.assertTrue(
                    operation_matches_request(dell_record, "transfer-review", lenovo_record["params"]),
                    (source, dell_record.get("params"), lenovo_record.get("params")),
                )
                self.assertTrue(
                    operation_matches_request(lenovo_record, "transfer-review", dell_record["params"]),
                    source,
                )

                reconcile_file = root / f"reconcile-{source}.json"
                reconcile_file.write_text(json.dumps({
                    "op_id": op_id,
                    "command": "transfer-review",
                    "params": dell_record["params"],
                    "pre_write": dell_record.get("pre_write") or {},
                }), encoding="utf-8")
                resume_args = [
                    "resume", "--op-id", op_id, "--reconcile-file", str(reconcile_file),
                    "--mode", "lenovo-local", "--state-dir", str(lenovo_state),
                    "--log-file", str(root / "resume.log.jsonl"),
                ]
                code, out = cli(resume_args, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (source, out))
                self.assertEqual(out["error"]["code"], "transfer_review_reconcile_incomplete", (source, out))
                self.assertNotEqual(out["error"]["code"], "reply_identity_unconfirmed", (source, out))

    def test_bridge_changed_input_bytes_are_refused_before_send_and_at_receiver(self) -> None:
        for source in ("file", "live"):
            with self.subTest(source=source, stage="sender"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg, params = _prepared_bridge_params(root, source, f"op-{source}-sender")
                if source == "file":
                    original = Path(params["input_file"])
                else:
                    original = Path(params["input_file_dell"])
                original.write_bytes(original.read_bytes() + b" ")
                with self.assertRaises(TGitlabError) as ctx:
                    build_lenovo_argv("transfer-review", {**params, "op_id": "op-sender"}, cfg, "op-sender")
                self.assertEqual(ctx.exception.code, "transfer_input_digest_mismatch", source)

            with self.subTest(source=source, stage="receiver"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg, params = _prepared_bridge_params(root, source, f"op-{source}-receiver")
                argv, _ = build_lenovo_argv(
                    "transfer-review", {**params, "op_id": "op-receiver"}, cfg, "op-receiver"
                )
                args = argv[4:]
                staged_input = Path(args[args.index("--input-file") + 1])
                staged_input.write_bytes(staged_input.read_bytes() + b" ")
                api = IdentityAPI(lines=["one", "two", "three"])
                code, out = cli(
                    args + [
                        "--state-dir", str(root / "lenovo-state"),
                        "--log-file", str(root / "lenovo.log.jsonl"),
                    ],
                    api,
                )
                self.assertEqual(code, EXIT_INVALID, (source, out))
                self.assertEqual(out["error"]["code"], "transfer_input_digest_mismatch", (source, out))
                self.assertEqual(api.calls, [], source)


if __name__ == "__main__":
    unittest.main()
