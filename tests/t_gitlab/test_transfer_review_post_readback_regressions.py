"""Focused regressions for strict note identity matching and POST readback binding."""

from __future__ import annotations

import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from test_transfer_review_identity import IdentityAPI
from transfer_review_fakes import (
    TransferReviewAPI,
    cli,
    comment,
    common,
    discussion,
    write_snapshot,
)
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION


class ReadbackAPI(TransferReviewAPI):
    """Transfer-review fake with post hooks and configurable lost POST replies."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.after_post = None
        self.after_individual_readback = None
        self.lose_post_reply_remaining = 0

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        if "/discussions/" in path and method == "GET":
            proc = super().__call__(argv, **kwargs)
            if proc.returncode == 0 and self.after_individual_readback is not None:
                callback = self.after_individual_readback
                self.after_individual_readback = None
                callback(self)
            return proc
        if path.endswith("/discussions") and method == "POST":
            if self.lose_post_reply_remaining > 0:
                self.lose_post_reply_remaining -= 1
                super().__call__(argv, **kwargs)
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 response lost after create")
            proc = super().__call__(argv, **kwargs)
            if proc.returncode == 0 and self.after_post is not None:
                self.after_post(self)
            return proc
        return super().__call__(argv, **kwargs)


class TransferReviewPostReadbackRegressionTests(unittest.TestCase):
    def test_final_readback_rejects_missing_note_author_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = ReadbackAPI()

            def strip_author_id(api: ReadbackAPI) -> None:
                api.discussions[-1]["notes"][0]["author"] = {"username": "reviewer-dev"}

            api.after_post = strip_author_id
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            row = out["rows"][0]
            self.assertFalse(row["confirmed"])
            self.assertEqual(row["status"], "pending_retry")
            self.assertEqual(row["error_code"], "readback_actor_mismatch")

    def test_post_readback_rejects_note_22_replacing_posted_note_11(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = ReadbackAPI()
            api.next_note_id = 10  # The POST creates note 11.

            def replace_posted_note(api: ReadbackAPI) -> None:
                original = copy.deepcopy(api.discussions[-1])
                self.assertEqual(original["notes"][0]["id"], 11)
                replacement = copy.deepcopy(original)
                replacement["id"] = "d-22"
                replacement["notes"][0]["id"] = 22
                api.discussions[:] = [replacement]

            api.after_individual_readback = replace_posted_note
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertFalse(out["rows"][0]["confirmed"])
            self.assertEqual(out["rows"][0]["status"], "pending_retry")
            self.assertEqual(out["rows"][0]["error_code"], "readback_missing")
            self.assertEqual(out["duplicates"], 0)

    def test_comment_line_author_mismatch_is_preserved_by_final_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.individual_author = "other-user"
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            row = out["rows"][0]
            self.assertFalse(row["confirmed"])
            self.assertEqual(row["status"], "pending_retry")
            self.assertEqual(row["error_code"], "readback_actor_mismatch")

    def test_final_readback_rejects_same_username_wrong_author_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.post_author = {"id": 10, "username": "reviewer-dev"}
            snapshot = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано"), comment("C2", "Второй", 2, "Согласовано")],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertEqual(api.post_attempts, 1)
            rows = out["rows"]
            self.assertFalse(rows[0]["confirmed"])
            self.assertEqual(rows[0]["status"], "pending_retry")
            self.assertEqual(rows[0]["error_code"], "readback_actor_mismatch")
            self.assertEqual(rows[1]["status"], "pending_retry")
            self.assertEqual(rows[1]["error_code"], "not_attempted_after_error")

    def test_immediate_readback_rejects_wrong_author_id_with_same_username(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.individual_author_id = 10
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(api.post_attempts, 1)
            row = out["rows"][0]
            self.assertFalse(row["confirmed"])
            self.assertEqual(row["error_code"], "readback_actor_mismatch")

    def test_account_switch_at_send_time_blocks_before_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.user_queue = [
                {"id": 9, "username": "reviewer-dev"},
                {"id": 10, "username": "other-user"},
            ]
            snapshot = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано"), comment("C2", "Второй", 2, "Согласовано")],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(api.post_attempts, 0)
            rows = out["rows"]
            self.assertEqual(rows[0]["status"], "pending_retry")
            self.assertEqual(rows[0]["error_code"], "gitlab_user_mismatch")
            self.assertEqual(rows[1]["status"], "pending_retry")
            self.assertEqual(rows[1]["error_code"], "not_attempted_after_error")

    def test_send_time_username_match_wrong_id_blocks_before_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.user_queue = [
                {"id": 9, "username": "reviewer-dev"},
                {"id": 10, "username": "reviewer-dev"},
            ]
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(out["rows"][0]["error_code"], "gitlab_user_mismatch")

    def test_matching_requires_known_note_and_discussion_ids(self) -> None:
        for missing in ("note_id", "discussion_id"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                existing = discussion("d-existing", 501, "Текст", "src/app.py", 1)
                if missing == "note_id":
                    existing["notes"][0].pop("id")
                else:
                    existing["id"] = None
                api = TransferReviewAPI(discussions=[existing])
                snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(out["rows"][0]["action"], "transfer_verbatim")
                self.assertEqual(out["rows"][0]["existing_note_ids"], [])

    def test_lost_post_recovery_confirms_and_retry_stays_duplicate_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = ReadbackAPI()
            api.lose_post_reply_remaining = 1
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])

            code, first = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, first)
            self.assertTrue(first["ok"])
            row = first["rows"][0]
            self.assertTrue(row["confirmed"])
            self.assertTrue(row["published"])
            self.assertEqual(row["status"], "confirmed")
            self.assertEqual(row["note_id"], 101)
            self.assertEqual(row["discussion_id"], "d-101")
            self.assertEqual(len(api.discussions), 1)
            self.assertEqual(api.post_attempts, 1)

            posts_before = api.post_attempts
            code, second = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, second)
            self.assertTrue(second["ok"])
            self.assertEqual(api.post_attempts, posts_before)
            self.assertEqual(len(api.discussions), 1)
            self.assertEqual(second["posted_this_run"], 0)
            self.assertEqual(second["duplicates"], 0)
            self.assertEqual(second["rows"][0]["status"], "already_published")


if __name__ == "__main__":
    unittest.main()
