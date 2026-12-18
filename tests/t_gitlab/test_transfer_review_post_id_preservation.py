"""Regressions for preserving known POST IDs across a failed first readback."""

from __future__ import annotations

import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from transfer_review_fakes import TransferReviewAPI, cli, comment, common, write_snapshot
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION


class FirstReadbackAPI(TransferReviewAPI):
    """Transfer-review fake with a pre-readback hook and a lost POST reply."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.after_post = None
        self.fail_first_readback = False
        self.lose_post_reply = False

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        if path.endswith("/discussions") and method == "POST":
            if self.lose_post_reply:
                self.lose_post_reply = False
                super().__call__(argv, **kwargs)
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 response lost after create")
            proc = super().__call__(argv, **kwargs)
            if proc.returncode == 0 and self.after_post is not None:
                self.after_post(self)
            return proc
        if "/discussions/" in path and method == "GET" and self.fail_first_readback:
            self.fail_first_readback = False
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 readback failed")
        return super().__call__(argv, **kwargs)


class TransferReviewPostIdPreservationTests(unittest.TestCase):
    def test_substituted_note_before_first_readback_stays_pending_with_post_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FirstReadbackAPI()
            api.next_note_id = 10  # The POST creates note 11.

            def replace_posted_note(api: FirstReadbackAPI) -> None:
                original = copy.deepcopy(api.discussions[-1])
                self.assertEqual(original["notes"][0]["id"], 11)
                replacement = copy.deepcopy(original)
                replacement["id"] = "d-22"
                replacement["notes"][0]["id"] = 22
                api.discussions[:] = [replacement]

            api.after_post = replace_posted_note
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                 "--op-id", "op-preserve", *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            row = out["rows"][0]
            self.assertFalse(row["confirmed"])
            self.assertEqual(row["status"], "pending_retry")
            self.assertEqual(row["error_code"], "readback_verification_failed")
            self.assertEqual(row["note_id"], 11)
            self.assertEqual(row["discussion_id"], "d-11")
            self.assertEqual(out["duplicates"], 0)
            resume = ["resume", "--op-id", "op-preserve", *common(root)]
            for nid, did in [(22, "d-22"), (11, "d-22"), (22, "d-11")]:
                api.discussions[0]["id"] = did
                api.discussions[0]["notes"][0]["id"] = nid
                code, out = cli(resume, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            api.discussions[0]["notes"][0]["id"] = 11
            code, out = cli(resume, api)
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(api.post_attempts, 1)

    def test_failed_first_readback_preserves_post_ids_for_final_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FirstReadbackAPI()
            api.fail_first_readback = True
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            row = out["rows"][0]
            self.assertTrue(row["confirmed"])
            self.assertEqual(row["status"], "confirmed")
            self.assertEqual(row["note_id"], 101)
            self.assertEqual(row["discussion_id"], "d-101")
            self.assertEqual(out["posted_this_run"], 1)
            self.assertEqual(out["errors"], [])

    def test_no_id_lost_post_recovery_still_confirms_and_stays_duplicate_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FirstReadbackAPI()
            api.lose_post_reply = True
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, first = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, first)
            self.assertTrue(first["ok"])
            row = first["rows"][0]
            self.assertTrue(row["confirmed"])
            self.assertEqual(row["note_id"], 101)
            self.assertEqual(row["discussion_id"], "d-101")
            self.assertEqual(len(api.discussions), 1)
            self.assertEqual(api.post_attempts, 1)

            code, second = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, second)
            self.assertEqual(api.post_attempts, 1)
            self.assertEqual(second["posted_this_run"], 0)
            self.assertEqual(second["duplicates"], 0)
            self.assertEqual(second["rows"][0]["status"], "already_published")


if __name__ == "__main__":
    unittest.main()
