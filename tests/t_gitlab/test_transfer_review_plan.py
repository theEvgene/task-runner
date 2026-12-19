"""Offline plan/table/validation tests for `t-gitlab transfer-review`."""

from __future__ import annotations

import tempfile
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch
from pathlib import Path

from test_transfer_review_identity import IdentityAPI
from transfer_review_fakes import TransferReviewAPI, cli, comment, common, discussion, write_snapshot
from transfer_review_fakes import MR_URL
from t_gitlab.models import EXIT_INVALID, EXIT_OK, TGitlabError
from t_gitlab.transfer_review_input import _gh, load_review_input
from t_gitlab.transfer_review_rules import (
    ACTION_LABELS,
    classify_response,
    find_github_links,
    format_summary_report,
    is_agent_service_message,
)


class TransferReviewPlanTests(unittest.TestCase):
    def test_five_plan_actions_table_and_already_published_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = discussion("d-existing", 501, "Комментарий к C5", "src/app.py", 5)
            api = TransferReviewAPI(discussions=[existing])
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Перенести как есть", 1, "Согласовано"),
                    comment("C2", "Поправь формулировку", 2, "Перепиши с примером", edited_body="**Исправленный** текст с примером"),
                    comment("C3", "Временное замечание", 3, "Убери"),
                    comment("C4", "Открытый вопрос", 4, "Нет ответа"),
                    comment("C5", "Комментарий к C5", 5, "Согласовано"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["planned"])
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(
                [row["action"] for row in out["rows"]],
                ["transfer_verbatim", "rewrite_and_transfer", "exclude", "leave_pending", "already_published"],
            )
            self.assertEqual(
                [row["action_label"] for row in out["rows"]],
                [
                    ACTION_LABELS["transfer_verbatim"],
                    ACTION_LABELS["rewrite_and_transfer"],
                    ACTION_LABELS["exclude"],
                    ACTION_LABELS["leave_pending"],
                    ACTION_LABELS["already_published"],
                ],
            )
            self.assertEqual(out["rows"][1]["body"], "**Исправленный** текст с примером")
            self.assertEqual(out["rows"][4]["existing_note_ids"], [501])
            self.assertEqual(out["rows"][4]["duplicates"], 0)

            table = out["table"]
            self.assertIn("| Комментарий | Твой ответ | Действие |", table)
            self.assertIn("| C1 | Согласовано | Перенести дословно |", table)
            self.assertIn("| C2 | Перепиши с примером | Исправить и перенести |", table)
            self.assertIn("| C3 | Убери | Исключить |", table)
            self.assertIn("| C4 | Нет ответа | Оставить на рассмотрении |", table)
            self.assertIn("| C5 | Согласовано | Уже опубликован, пропустить |", table)
            self.assertEqual(
                list(out["summary"].keys()),
                ["Согласовано", "Опубликовано", "Подтверждено", "Ожидают повтора", "Дубликатов"],
            )
            self.assertEqual(out["summary"]["Согласовано"], 3)
            self.assertEqual(out["summary"]["Опубликовано"], 1)
            self.assertEqual(out["summary"]["Ожидают повтора"], 0)
            self.assertEqual(out["summary"]["Дубликатов"], 0)
            self.assertEqual(out["report"], format_summary_report(out["summary"]))

    def test_response_classification_and_link_detection_helpers(self) -> None:
        self.assertEqual(classify_response("Согласовано"), "transfer_verbatim")
        self.assertEqual(classify_response("Перепиши с примером"), "rewrite_and_transfer")
        for reply in ("not approved, rewrite", "rewrite, do not approve", "не согласен, перепиши",
                      "не исправь", "don't edit", "нет, перепиши"):
            with self.subTest(reply=reply):
                self.assertEqual(classify_response(reply), "leave_pending")
        self.assertEqual(classify_response("Убери"), "exclude")
        self.assertEqual(classify_response("Нет ответа"), "leave_pending")
        self.assertEqual(classify_response("Не согласен"), "leave_pending")
        raw = find_github_links("See https://github.com/org/repo/pull/27#discussion_r1")
        hidden = find_github_links("See [details](https://github.com/org/repo/blob/main/app.py#L1)")
        self.assertTrue(any("github.com/org/repo/pull/27" in item for item in raw))
        self.assertTrue(any("github.com/org/repo/blob/main/app.py" in item for item in hidden))
        self.assertTrue(is_agent_service_message("Служебное сообщение: проверка завершена"))
        self.assertTrue(is_agent_service_message("Automated comment: review finished"))
        self.assertTrue(is_agent_service_message("Copied note\n\n<!-- mirror-mr:abc -->"))

    def test_invalid_cli_snapshot_and_pr_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Body", 1, "Согласовано")])
            api = TransferReviewAPI()
            code, out = cli(
                ["transfer-review", "--pr", "27", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "invalid_transfer_action")

            code, out = cli(
                ["transfer-review", "--pr", "27", "--plan", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "invalid_transfer_action")

            code, out = cli(
                ["transfer-review", "--pr", "28", "--plan", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "transfer_pr_mismatch")

            code, out = cli(
                ["transfer-review", "--pr", "27", "--plan", "--input-file", str(root / "missing.json"), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "file_not_found")

    def test_invalid_snapshot_pr_is_rejected_before_any_api_read(self) -> None:
        for snapshot_pr, requested in ((27.5, "27"), (True, "1"), ("abc", "27")):
            with self.subTest(snapshot_pr=snapshot_pr), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                snapshot = write_snapshot(root, [comment("C1", "Body", 1, "approved")], pr=snapshot_pr)
                api = IdentityAPI()
                code, out = cli(
                    ["transfer-review", "--pr", requested, "--plan", "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_INVALID, out)
                self.assertIn("error", out)
                self.assertEqual(api.calls, [])


class LiveMirrorTargetTests(unittest.TestCase):
    @patch("t_gitlab.transfer_review_input.subprocess.run")
    def test_strict_github_utf8(self, run):
        run.return_value = CompletedProcess([], 0, b'{"body":"bad\xff"}', b"")
        with self.assertRaisesRegex(TGitlabError, "UTF-8"):
            _gh(["api"])
        body = 'Комментарий **тест**'
        run.return_value = CompletedProcess([], 0, body.encode("utf-8"), b"")
        self.assertEqual(_gh(["api"]), body)

    def load(self, body, url=None):
        meta = {"url": "https://github.com/org/svc/pull/27", "body": body}
        with patch("t_gitlab.transfer_review_input._gh_json", side_effect=[meta, []]):
            return load_review_input({"pr": 27, "repo": "org/svc", "url": url})["mr_url"]

    def test_only_marker_selects_target(self):
        body = f"Related {MR_URL}1\r\nMirror of {MR_URL}\r\n"
        self.assertEqual(self.load(body), MR_URL)

    def test_unbound_or_ambiguous_requires_explicit_url(self):
        for body in (MR_URL, f"Mirror of {MR_URL}1\nMirror of {MR_URL}", f"Mirror of {MR_URL} extra"):
            with self.subTest(body=body):
                with self.assertRaises(TGitlabError):
                    self.load(body)
                self.assertEqual(self.load(body, MR_URL), MR_URL)


if __name__ == "__main__":
    unittest.main()
