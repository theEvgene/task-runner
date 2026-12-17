"""Regressions for requiring an explicit affirmative review decision."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from transfer_review_fakes import TransferReviewAPI, cli, comment, common, write_snapshot
from t_gitlab.models import EXIT_OK
from t_gitlab.transfer_review_rules import classify_response


class TransferReviewAffirmativeRegressionTests(unittest.TestCase):
    def test_negated_and_ambiguous_responses_stay_pending(self) -> None:
        replies = (
            "I cannot approve this",
            "I can't approve this",
            "Cannot approve",
            "I cannot approve this yet",
            "nothing here can approve this",
            "maybe approve",
            "I might approve later",
            "approve?",
            "yes?",
            "I think yes",
            "approved if tests pass",
            "looks ok",
            "ok maybe",
            "да, наверное",
            "да, но не сейчас",
        )
        for reply in replies:
            with self.subTest(reply=reply):
                self.assertEqual(classify_response(reply), "leave_pending")

    def test_explicit_affirmatives_still_transfer_verbatim(self) -> None:
        for reply in ("Согласовано", "Согласовано.", "OK", "I approve", "Yes, approve", "Да, переноси"):
            with self.subTest(reply=reply):
                self.assertEqual(classify_response(reply), "transfer_verbatim")

    def test_apply_makes_zero_posts_for_negative_and_ambiguous_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Текст 1", 1, "I cannot approve this"),
                    comment("C2", "Текст 2", 2, "maybe approve"),
                    comment("C3", "Текст 3", 3, "approve?"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertEqual([row["action"] for row in out["rows"]], ["leave_pending"] * 3)
            self.assertEqual([row["status"] for row in out["rows"]], ["leave_pending"] * 3)
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(api.successful_posts, 0)
            self.assertEqual(api.discussions, [])


if __name__ == "__main__":
    unittest.main()
