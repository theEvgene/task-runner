"""Regression tests for transfer-review prepared and staged input digest binding."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transfer_review_fakes import comment, write_snapshot
from t_gitlab.bridge_stage import _stage_text_file, build_lenovo_argv
from t_gitlab.models import EXIT_INVALID, TGitlabError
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


if __name__ == "__main__":
    unittest.main()
