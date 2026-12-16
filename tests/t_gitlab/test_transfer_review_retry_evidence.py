"""Regression tests for transfer-review retry evidence, input digests, and reconcile gates."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_transfer_review_identity import IdentityAPI, note_discussion, seed_operation
from transfer_review_fakes import MR_URL, SHA_A, comment, common, write_snapshot
from t_gitlab.bridge_stage import build_lenovo_argv
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError
from t_gitlab.state import StateStore
from t_gitlab.transfer_review_evidence import (
    bind_transfer_input,
    prepare_bridge_transfer_params,
    verify_transfer_input,
)


def _state_record(root: Path, op_id: str) -> dict:
    return StateStore(root / "state").get_operation(op_id) or {}


class TransferReviewRetryEvidenceTests(unittest.TestCase):
    def test_same_path_input_change_on_same_op_id_fails_without_clearing_frozen_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Первый", 1, "Согласовано"),
                    comment("C2", "Второй", 2, "Согласовано"),
                    comment("C3", "Третий", 3, "Согласовано"),
                ],
            )
            api.fail_post_at = 2
            args = [
                "transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                "--op-id", "op-same-path", *common(root),
            ]
            code, first = cli_args(args, api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, first)
            before = _state_record(root, "op-same-path")
            self.assertEqual(before["mr_url"], MR_URL)
            self.assertEqual(len(before["pre_write"]["approved_rows"]), 3)

            # Rewrite the exact same --input-file path with different bytes.
            write_snapshot(
                root,
                [
                    comment("C1", "Первый", 1, "Согласовано"),
                    comment("C2", "Изменённый текст", 2, "Согласовано"),
                ],
            )
            api.fail_post_at = None
            attempts_before = api.post_attempts
            code, second = cli_args(args, api)
            self.assertEqual(code, EXIT_INVALID, second)
            self.assertEqual(second["error"]["code"], "op_id_request_mismatch")
            self.assertEqual(api.post_attempts, attempts_before)
            after = _state_record(root, "op-same-path")
            self.assertEqual(after["pre_write"], before["pre_write"])
            self.assertEqual(after["mr_url"], before["mr_url"])
            self.assertEqual(after["status"], before["status"])

    def test_interrupted_same_input_retry_preserves_frozen_rows_and_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Первый", 1, "Согласовано"),
                    comment("C2", "Второй", 2, "Согласовано"),
                    comment("C3", "Третий", 3, "Согласовано"),
                ],
            )
            api.fail_post_at = 2
            args = [
                "transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                "--op-id", "op-retry", *common(root),
            ]
            code, first = cli_args(args, api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, first)
            before = _state_record(root, "op-retry")
            self.assertEqual(before["mr_url"], MR_URL)
            self.assertEqual(
                [row["action"] for row in before["pre_write"]["approved_rows"]],
                ["transfer_verbatim"] * 3,
            )

            observations: list[dict] = []
            api.fail_post_at = None
            api.on_post = lambda: observations.append(_state_record(root, "op-retry"))
            code, second = cli_args(args, api)
            self.assertEqual(code, EXIT_OK, second)
            self.assertTrue(second["ok"])
            self.assertTrue(observations)
            for record in observations:
                self.assertEqual(record["mr_url"], MR_URL)
                self.assertEqual(record["pre_write"], before["pre_write"])
            after = _state_record(root, "op-retry")
            self.assertEqual(after["mr_url"], MR_URL)
            self.assertEqual(after["pre_write"], before["pre_write"])
            self.assertEqual(after["status"], "completed")


class TransferReviewInputDigestTests(unittest.TestCase):
    def test_parser_rechecks_bytes_after_receiver_verification(self):
        from t_gitlab.transfer_review_input import load_review_input
        with tempfile.TemporaryDirectory() as tmp:
            path = write_snapshot(Path(tmp), [comment("C1", "Original", 1, "Согласовано")])
            params = bind_transfer_input({"pr": 27, "input_file": str(path)})
            verify_transfer_input(params)
            write_snapshot(Path(tmp), [comment("C1", "Changed", 1, "Согласовано")])
            with self.assertRaises(TGitlabError) as caught:
                load_review_input(params)
            self.assertEqual(caught.exception.code, "transfer_input_digest_mismatch")

    def test_receiver_rejects_wrong_missing_and_empty_input_digest_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()

            api = IdentityAPI()
            code, out = cli_args(
                [
                    "transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot),
                    "--input-sha256", "0" * 64, *common(root),
                ],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "transfer_input_digest_mismatch")
            self.assertEqual(api.calls, [])

            api = IdentityAPI()
            code, out = cli_args(
                [
                    "transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot),
                    "--input-sha256", digest, *common(root),
                ],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)

            with self.assertRaises(TGitlabError) as ctx:
                bind_transfer_input({"input_file": str(snapshot)}, expected_sha256="")
            self.assertEqual(ctx.exception.code, "transfer_input_digest_invalid")

            with self.assertRaises(TGitlabError) as ctx:
                verify_transfer_input({"input_file": str(snapshot)})
            self.assertEqual(ctx.exception.code, "transfer_input_digest_missing")

            empty = root / "empty.json"
            empty.write_bytes(b"")
            with self.assertRaises(TGitlabError) as ctx:
                bind_transfer_input({"input_file": str(empty)})
            self.assertEqual(ctx.exception.code, "transfer_input_invalid")

    def test_bridge_argv_binds_digest_and_receiver_detects_changed_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            cfg = {
                "lenovo_python": sys.executable,
                "lenovo_checkout": "C:/tools/task-runner",
                "shared_dell_dir": str(root / "dell-share"),
                "shared_lenovo_dir": "C:/bridge/share",
            }
            staged: list[Path] = []
            argv, _ = build_lenovo_argv(
                "transfer-review",
                {
                    "pr": 27, "plan": False, "apply": True, "url": MR_URL,
                    "expected_sha": SHA_A, "input_file": str(snapshot),
                },
                cfg,
                "op-digest",
                staged_out=staged,
            )
            self.assertIn("--input-sha256", argv)
            self.assertEqual(argv[argv.index("--input-sha256") + 1], digest)
            self.assertIn("--input-file", argv)
            staged_input = staged[0]
            self.assertEqual(staged_input.read_bytes(), snapshot.read_bytes())

            staged_input.write_bytes(staged_input.read_bytes() + b" ")
            api = IdentityAPI()
            code, out = cli_args(
                [
                    "transfer-review", "--pr", "27", "--plan", "--input-file", str(staged_input),
                    "--input-sha256", digest, *common(root),
                ],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "transfer_input_digest_mismatch")
            self.assertEqual(api.calls, [])

    def test_bridge_staging_rejects_changed_local_bytes_and_live_prep_binds_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            expected = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            cfg = {
                "lenovo_python": sys.executable,
                "lenovo_checkout": "C:/tools/task-runner",
                "shared_dell_dir": str(root / "dell-share"),
                "shared_lenovo_dir": "C:/bridge/share",
            }
            write_snapshot(root, [comment("C1", "Изменённый текст", 1, "Согласовано")])
            with self.assertRaises(TGitlabError) as ctx:
                build_lenovo_argv(
                    "transfer-review",
                    {
                        "pr": 27, "plan": False, "apply": True, "url": MR_URL,
                        "expected_sha": SHA_A, "input_file": str(snapshot),
                        "input_sha256": expected,
                    },
                    cfg,
                    "op-changed",
                )
            self.assertEqual(ctx.exception.code, "transfer_input_digest_mismatch")

            with self.assertRaises(TGitlabError) as ctx:
                build_lenovo_argv(
                    "transfer-review",
                    {
                        "pr": 27, "plan": False, "apply": True, "url": MR_URL,
                        "expected_sha": SHA_A, "input_file": "C:/bridge/share/missing.json",
                        "input_file_prestaged": True,
                        "input_file_dell": str(root / "missing.json"),
                        "input_sha256": expected,
                    },
                    cfg,
                    "op-missing-staged",
                )
            self.assertEqual(ctx.exception.code, "transfer_input_unreadable")

            staged_file = root / "prepared.json"
            staged_file.write_text('{"schema":"t-gitlab/transfer-review-input/1","pr":27,"comments":[]}', encoding="utf-8")
            staged_digest = hashlib.sha256(staged_file.read_bytes()).hexdigest()
            prepared = {
                "pr": 27, "plan": True, "apply": False,
                "input_file": "C:/bridge/share/t-gitlab-staging/prepared.json",
                "input_file_prestaged": True,
                "input_file_dell": str(staged_file),
            }
            with patch(
                "t_gitlab.transfer_review_input.prepare_bridge_transfer_input",
                return_value=prepared,
            ):
                bound = prepare_bridge_transfer_params({"pr": 27, "plan": True, "apply": False}, cfg=cfg, op_id="op-live")
            self.assertEqual(bound["input_sha256"], staged_digest)


class TransferReviewResumeEvidenceTests(unittest.TestCase):
    def _seed_fallback(
        self,
        root: Path,
        snapshot: Path,
        *,
        digest: str | None,
        pre_write_overrides: dict | None = None,
        op_id: str = "op-resume",
    ) -> None:
        pre_write = {
            "destination": MR_URL,
            "mr_url": MR_URL,
            "expected_sha": SHA_A,
            "actor": "reviewer-dev",
            "actor_id": 9,
            "baseline_complete": True,
        }
        pre_write.update(pre_write_overrides or {})
        params = {
            "pr": 27, "plan": False, "apply": True, "url": MR_URL,
            "input_file": str(snapshot), "expected_sha": SHA_A,
            **({"input_sha256": digest} if digest is not None else {}),
        }
        StateStore(root / "state").upsert_operation(
            op_id,
            {
                "command": "transfer-review", "mode": "lenovo-local",
                "params": params, "pre_write": pre_write, "status": "unknown",
            },
        )

    def test_empty_frozen_rows_never_verify_as_zero_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            seed_operation(root, snapshot, [])
            api = IdentityAPI(discussions=[])
            code, out = cli_args(["resume", "--op-id", "op-resume", *common(root)], api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"]["code"], "transfer_review_reconcile_frozen_invalid")
            self.assertEqual(api.calls, [])

    def test_missing_frozen_actor_or_expected_sha_refuses_verification(self) -> None:
        rows = [{"comment": "C1", "action": "transfer_verbatim", "body": "Текст", "path": "src/app.py", "new_line": 1}]
        cases = [
            ("actor", {"actor": None}, "transfer_review_reconcile_missing_input"),
            ("actor_id", {"actor_id": None}, "transfer_review_reconcile_missing_input"),
            ("expected_sha", {"expected_sha": ""}, "transfer_review_reconcile_sha_missing"),
        ]
        for name, overrides, expected in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
                store = StateStore(root / "state")
                pre_write = {
                    "destination": MR_URL, "mr_url": MR_URL, "approved_rows": rows,
                    "expected_sha": SHA_A, "actor": "reviewer-dev", "actor_id": 9,
                    "baseline_complete": True,
                }
                pre_write.update(overrides)
                store.upsert_operation(
                    "op-resume",
                    {
                        "command": "transfer-review", "mode": "lenovo-local",
                        "params": {"pr": 27, "plan": False, "apply": True, "url": MR_URL,
                                   "input_file": str(snapshot), "expected_sha": SHA_A},
                        "pre_write": pre_write, "status": "unknown",
                    },
                )
                api = IdentityAPI(discussions=[])
                code, out = cli_args(["resume", "--op-id", "op-resume", *common(root)], api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
                self.assertFalse(out["ok"])
                self.assertEqual(out["error"]["code"], expected)

    def test_fallback_input_requires_bound_digest_and_never_verifies_empty_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            approved = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")], name="approved.json")
            approved_digest = hashlib.sha256(approved.read_bytes()).hexdigest()
            empty_rows = write_snapshot(root, [comment("C1", "Текст", 1, None)], name="empty-rows.json")
            empty_digest = hashlib.sha256(empty_rows.read_bytes()).hexdigest()

            cases = [
                ("missing-digest", approved, None, "transfer_review_reconcile_missing_input"),
                ("wrong-digest", approved, "0" * 64, "transfer_review_reconcile_input_invalid"),
                ("empty-rows", empty_rows, empty_digest, "transfer_review_reconcile_missing_input"),
            ]
            for name, snapshot, digest, expected in cases:
                with self.subTest(case=name):
                    op_id = f"op-{name}"
                    self._seed_fallback(root, snapshot, digest=digest, op_id=op_id)
                    api = IdentityAPI(discussions=[])
                    code, out = cli_args(["resume", "--op-id", op_id, *common(root)], api)
                    self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
                    self.assertFalse(out["ok"])
                    self.assertEqual(out["error"]["code"], expected)

    def test_fallback_truncated_or_unreadable_input_is_exit_5_and_valid_fallback_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")], name="valid.json")
            valid_digest = hashlib.sha256(valid.read_bytes()).hexdigest()
            truncated = root / "truncated.json"
            truncated.write_text('{"schema": ', encoding="utf-8")
            truncated_digest = hashlib.sha256(truncated.read_bytes()).hexdigest()
            self._seed_fallback(root, truncated, digest=truncated_digest, op_id="op-truncated")
            api = IdentityAPI(discussions=[])
            code, out = cli_args(["resume", "--op-id", "op-truncated", *common(root)], api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"]["code"], "transfer_review_reconcile_input_invalid")

            self._seed_fallback(root, valid, digest=valid_digest, op_id="op-valid")
            api = IdentityAPI(discussions=[note_discussion("d1", 101, "Текст", line=1)])
            code, out = cli_args(["resume", "--op-id", "op-valid", *common(root)], api)
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertTrue(out["reconciled"])
            self.assertEqual(out["confirmed"], 1)


def cli_args(argv: list[str], api: IdentityAPI | None = None) -> tuple[int, dict]:
    from transfer_review_fakes import cli
    return cli(argv, api)


if __name__ == "__main__":
    unittest.main()
