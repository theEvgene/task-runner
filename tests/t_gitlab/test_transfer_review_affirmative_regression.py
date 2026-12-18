"""Regressions for requiring an explicit affirmative review decision."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from transfer_review_fakes import TransferReviewAPI, cli, comment, common, discussion, write_snapshot
from t_gitlab.models import EXIT_BLOCKED, EXIT_OK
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

    def test_rewrite_requires_explicit_instruction_and_rejects_questions(self) -> None:
        replies = (
            "Is this fixed?",
            "Is this fixed",
            "This is fixed",
            "The fix looks good",
            "prefix edit",
            "editor approved",
            "This was edited",
            "Should I fix it?",
            "Can you rewrite this?",
            "Это исправлено?",
            "Это исправлено",
            "Файл изменился",
            "Переформулировка готова",
            "Сокращение уже сделано",
            "Можно переписать",
            "Переписать?",
            "Исправить ли это",
            "Где исправление?",
        )
        for reply in replies:
            with self.subTest(reply=reply):
                self.assertEqual(classify_response(reply), "leave_pending")

    def test_explicit_rewrite_instructions_with_example_still_rewrite(self) -> None:
        for reply in (
            "Перепиши с примером",
            "Пожалуйста, перепиши с примером",
            "Исправь формулировку",
            "Добавь пример",
            "Rewrite with an example",
            "Please rewrite with an example",
            "Fix the typo",
            "Add an example",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(classify_response(reply), "rewrite_and_transfer")

    def test_apply_makes_zero_posts_for_rewrite_question_with_edited_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Текст 1", 1, "Is this fixed?", edited_body="new"),
                    comment("C2", "Текст 2", 2, "Это исправлено?", edited_body="new"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertEqual([row["action"] for row in out["rows"]], ["leave_pending", "leave_pending"])
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(api.successful_posts, 0)
            self.assertEqual(api.discussions, [])

    def test_apply_preserves_explicit_rewrite_with_example(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            edited = "**Исправленный** текст с примером"
            snapshot = write_snapshot(
                root,
                [comment("C1", "Исходный текст", 1, "Перепиши с примером", edited_body=edited)],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertEqual([row["action"] for row in out["rows"]], ["rewrite_and_transfer"])
            self.assertEqual(api.post_attempts, 1)
            self.assertEqual(api.successful_posts, 1)
            self.assertEqual(api.posted_bodies, [edited])

    def test_plan_rejects_rewrite_missing_edited_body_matching_original_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "Исходный текст"
            api = TransferReviewAPI(
                discussions=[discussion("d-original", 501, original, "src/app.py", 1)]
            )
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", original, 1, "Перепиши с примером"),
                    comment("C2", "Второй одобренный текст", 2, "Согласовано"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            row = out["rows"][0]
            self.assertTrue(row["blocked"])
            self.assertEqual(row["reason"], "rewrite_missing_edited_body")
            self.assertNotEqual(row["action"], "already_published")
            self.assertEqual(api.post_attempts, 0)

    def test_apply_rejects_rewrite_missing_edited_body_without_send_or_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "Исходный текст"
            existing = discussion("d-original", 501, original, "src/app.py", 1)
            api = TransferReviewAPI(discussions=[existing])
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", original, 1, "Перепиши с примером"),
                    comment("C2", "Второй одобренный текст", 2, "Согласовано"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_rejected")
            rejected = out["error"]["details"]["rejected"]
            self.assertEqual([item["comment"] for item in rejected], ["C1"])
            self.assertEqual(rejected[0]["issues"][0]["reason"], "rewrite_missing_edited_body")
            self.assertNotEqual(out.get("ok"), True)
            self.assertFalse(any(row.get("confirmed") for row in out.get("rows", [])))
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(api.successful_posts, 0)
            self.assertEqual(api.discussions, [existing])

    def test_plan_and_apply_accept_rewrite_with_edited_body_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = "Исходный текст"
            edited = "**Исправленный** текст с примером"
            api = TransferReviewAPI(
                discussions=[discussion("d-original", 501, original, "src/app.py", 1)]
            )
            snapshot = write_snapshot(
                root,
                [comment("C1", original, 1, "Перепиши с примером", edited_body=edited)],
            )
            code, plan = cli(
                ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, plan)
            self.assertEqual(plan["rows"][0]["action"], "rewrite_and_transfer")
            self.assertFalse(plan["rows"][0]["blocked"])
            self.assertIsNone(plan["rows"][0]["reason"])
            self.assertEqual(api.post_attempts, 0)

            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertTrue(out["rows"][0]["confirmed"])
            self.assertEqual(api.posted_bodies, [edited])
            self.assertEqual(api.post_attempts, 1)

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
