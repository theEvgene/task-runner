"""Offline apply/safety/partial-retry tests for `t-gitlab transfer-review`."""

from __future__ import annotations

import hashlib
import os
import shlex
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_transfer_review_identity import IdentityAPI
from transfer_review_fakes import (
    MR_URL,
    OTHER_SHA,
    SHA_A,
    SHA_B,
    TransferReviewAPI,
    cli,
    comment,
    common,
    discussion,
    write_snapshot,
)
from t_gitlab import auto_lock
from t_gitlab.bridge_stage import build_lenovo_argv
from t_gitlab.cli_parser import _build_parser
from t_gitlab.gitlab_client import GitLabClient
from t_gitlab.models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION
from t_gitlab.state import StateStore
from t_gitlab.transfer_review import _next_action_retry
from t_gitlab.transfer_review_exec import execute_transfer_review
from t_gitlab.transfer_review_rules import format_summary_report
from t_gitlab.validate import extract_and_validate_params


class TransferReviewApplyTests(unittest.TestCase):
    def test_stale_duplicate_blocks_fresh_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI(discussions=[discussion("d1", 11, "Existing", "src/app.py", 1)])
            snapshot = write_snapshot(root, [
                comment("C1", "Existing", 1, "Согласовано", commit_id=SHA_B),
                comment("C2", "Fresh", 2, "Согласовано", commit_id=SHA_A),
            ])
            code, out = cli(["transfer-review", "--pr", "27", "--apply", "--input-file",
                             str(snapshot), *common(root)], api)
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_sha_drift")

    def test_apply_transfers_only_approved_comments_and_preserves_edits_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            verbatim_body = "  Дословный текст\nс отступами и переносом  \n"
            edited_body = "  Исправленный текст\n\nс примером\n"
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", verbatim_body, 1, "Согласовано", line_text="line1"),
                    comment("C2", "Исходный текст", 2, "Перепиши с примером", edited_body=edited_body, line_text="line2"),
                    comment("C3", "Исключить меня", 3, "Убери"),
                    comment("C4", "Пока без ответа", 4, None),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertFalse(out["partial"])
            self.assertEqual(api.post_attempts, 2)
            self.assertEqual(api.successful_posts, 2)
            self.assertEqual(api.posted_bodies, [verbatim_body, edited_body])
            self.assertEqual(api.readback_calls, 2)
            self.assertEqual(len(api.discussions), 2)
            self.assertEqual(out["posted_this_run"], 2)
            self.assertEqual(out["readback_verified"], 2)
            self.assertEqual(out["duplicates"], 0)
            self.assertEqual(
                out["summary"],
                {
                    "Согласовано": 2,
                    "Опубликовано": 2,
                    "Подтверждено": 2,
                    "Ожидают повтора": 0,
                    "Дубликатов": 0,
                },
            )
            self.assertEqual(
                out["counts"],
                {"agreed": 2, "published": 2, "confirmed": 2, "pending_retry": 0, "duplicates": 0},
            )
            self.assertEqual(out["report"], format_summary_report(out["summary"]))
            self.assertEqual(out["next_actions"], [])

            rows = {row["comment"]: row for row in out["rows"]}
            self.assertEqual(rows["C1"]["status"], "confirmed")
            self.assertEqual(rows["C2"]["status"], "confirmed")
            self.assertTrue(rows["C1"]["verified"])
            self.assertTrue(rows["C2"]["verified"])
            self.assertIsNotNone(rows["C1"]["note_id"])
            self.assertEqual(rows["C3"]["status"], "excluded")
            self.assertEqual(rows["C4"]["status"], "leave_pending")
            self.assertFalse(rows["C3"]["published"])
            self.assertFalse(rows["C4"]["published"])

    def test_apply_rejects_raw_and_hidden_github_links_before_any_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Смотри https://github.com/org/repo/pull/27#discussion_r1", 1, "Согласовано"),
                    comment("C2", "Смотри [детали](https://github.com/org/repo/blob/main/app.py#L1)", 2, "Согласовано"),
                    comment("C3", "Скрытая ссылка [тут](https://github.com/org/repo/pull/27)", 3, "Согласовано"),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_rejected")
            rejected = out["error"]["details"]["rejected"]
            self.assertEqual([item["comment"] for item in rejected], ["C1", "C2", "C3"])
            for item in rejected:
                self.assertEqual(item["issues"][0]["reason"], "github_link")
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(api.discussions, [])

    def test_apply_rejects_agent_service_messages_before_any_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [
                    comment("C1", "Служебное сообщение: ревью завершено агентом", 1, "Согласовано"),
                    comment("C2", "Automated comment generated by AI", 2, "Согласовано"),
                    comment("C3", "Обычный текст, но помечен как служебный", 3, "Согласовано", service_message=True),
                ],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_rejected")
            rejected = out["error"]["details"]["rejected"]
            self.assertEqual([item["comment"] for item in rejected], ["C1", "C2", "C3"])
            for item in rejected:
                self.assertEqual(item["issues"][0]["reason"], "agent_service_message")
            self.assertEqual(api.post_attempts, 0)

    def test_apply_rejects_stale_diff_head_before_post(self) -> None:
        # Reads 1-4 cover two preflights. Read 5 starts comment-line resolution.
        for first_stale in (1, 5):
            with self.subTest(first_stale=first_stale), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                api = TransferReviewAPI(head_sha=SHA_A, diff_head_sha=SHA_B, diff_head_from_read=first_stale)
                snapshot = write_snapshot(root, [comment("C1", "Text", 1, "yes")])
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(api.post_attempts, 0)
                self.assertFalse(out["ok"])
                if first_stale == 1:
                    self.assertEqual(code, EXIT_BLOCKED)
                    self.assertEqual(out["error"]["code"], "transfer_review_sha_drift")
                else:
                    self.assertNotEqual(code, EXIT_OK)
                    self.assertEqual(out["rows"][0]["error_code"], "sha_mismatch")

    def test_apply_refuses_sha_and_line_drift_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI(head_sha=SHA_B)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")], expected_sha=SHA_A)
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_sha_drift")
            self.assertEqual(out["error"]["details"]["expected_sha"], SHA_A)
            self.assertEqual(out["error"]["details"]["observed_sha"], SHA_B)
            self.assertEqual(api.post_attempts, 0)

            api = TransferReviewAPI()
            stale_comment = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано", expected_sha=OTHER_SHA)],
                name="stale-comment.json",
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(stale_comment), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_sha_drift")
            self.assertEqual(out["error"]["details"]["comment"], "C1")
            self.assertEqual(api.post_attempts, 0)

            api = TransferReviewAPI()
            bad_line = write_snapshot(
                root,
                [comment("C1", "Текст", 99, "Согласовано")],
                name="bad-line.json",
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(bad_line), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_line_drift")
            self.assertEqual(out["error"]["details"]["comment"], "C1")
            self.assertEqual(api.post_attempts, 0)

            api = TransferReviewAPI()
            bad_text = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано", line_text="old content")],
                name="bad-line-text.json",
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(bad_text), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_line_drift")
            self.assertEqual(out["error"]["details"]["expected_line_text"], "old content")
            self.assertEqual(out["error"]["details"]["observed_line_text"], "line1")
            self.assertEqual(api.post_attempts, 0)

    def test_apply_rejects_stale_commit_id_despite_current_expected_sha_before_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано", expected_sha=SHA_A, commit_id=SHA_B)],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "transfer_input_invalid")
            self.assertEqual(out["error"]["details"]["reason"], "stale_revision")
            self.assertEqual(out["error"]["details"]["commit_id"], SHA_B)
            self.assertEqual(out["error"]["details"]["expected_sha"], SHA_A)
            self.assertEqual(api.post_attempts, 0)
            self.assertEqual(api.discussions, [])

    def test_apply_accepts_commit_id_matching_current_expected_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            snapshot = write_snapshot(
                root,
                [comment("C1", "Текст", 1, "Согласовано", expected_sha=SHA_A, commit_id=SHA_A)],
            )
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertEqual(api.post_attempts, 1)
            self.assertEqual(api.successful_posts, 1)

    def test_partial_publication_6_of_8_then_idempotent_retry_sends_only_missing_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI(lines=[f"line{i}" for i in range(1, 9)])
            comments = [
                comment(f"C{i}", f"Замечание {i}", i, "Согласовано", line_text=f"line{i}")
                for i in range(1, 9)
            ]
            snapshot = write_snapshot(root, comments)
            api.fail_post_at = 7

            code, first = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, first)
            self.assertFalse(first["ok"])
            self.assertTrue(first["partial"])
            self.assertEqual(first["error"]["code"], "transfer_review_partial")
            self.assertEqual(
                first["summary"],
                {
                    "Согласовано": 8,
                    "Опубликовано": 6,
                    "Подтверждено": 6,
                    "Ожидают повтора": 2,
                    "Дубликатов": 0,
                },
            )
            self.assertEqual(
                first["counts"],
                {"agreed": 8, "published": 6, "confirmed": 6, "pending_retry": 2, "duplicates": 0},
            )
            self.assertEqual(first["posted_this_run"], 6)
            self.assertEqual(first["readback_verified"], 6)
            self.assertEqual(api.successful_posts, 6)
            self.assertEqual(api.post_attempts, 7)
            self.assertEqual(len(api.discussions), 6)
            self.assertEqual(first["report"], format_summary_report(first["summary"]))
            report_lines = first["report"].splitlines()
            self.assertEqual(len(report_lines), 5)
            self.assertEqual([line.split()[0] for line in report_lines[:2]], ["Согласовано", "Опубликовано"])
            self.assertEqual(report_lines[4].split(), ["Дубликатов", "0"])
            self.assertEqual(first["next_actions"][0]["kind"], "retry")
            self.assertIn("transfer-review --pr 27 --apply", first["next_actions"][0]["command"])
            rows = {row["comment"]: row for row in first["rows"]}
            self.assertEqual([rows[f"C{i}"]["status"] for i in range(1, 7)], ["confirmed"] * 6)
            self.assertEqual(rows["C7"]["status"], "pending_retry")
            self.assertEqual(rows["C8"]["status"], "pending_retry")
            self.assertEqual(rows["C8"]["error_code"], "not_attempted_after_error")
            self.assertEqual(first["error"]["details"]["pending_comment_ids"], ["C7", "C8"])

            api.fail_post_at = None
            posts_before = api.post_attempts
            code, second = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, second)
            self.assertTrue(second["ok"])
            self.assertFalse(second["partial"])
            self.assertEqual(api.post_attempts - posts_before, 2)
            self.assertEqual(api.successful_posts, 8)
            self.assertEqual(len(api.discussions), 8)
            self.assertEqual(len(set(api.posted_bodies)), 8)
            self.assertEqual(len(api.posted_bodies), 8)
            self.assertEqual(second["posted_this_run"], 2)
            self.assertEqual(second["readback_verified"], 8)
            self.assertEqual(second["duplicates"], 0)
            self.assertEqual(
                second["summary"],
                {
                    "Согласовано": 8,
                    "Опубликовано": 8,
                    "Подтверждено": 8,
                    "Ожидают повтора": 0,
                    "Дубликатов": 0,
                },
            )
            by_id = {row["comment"]: row for row in second["rows"]}
            self.assertEqual([by_id[f"C{i}"]["status"] for i in range(1, 7)], ["already_published"] * 6)
            self.assertEqual([by_id["C7"]["status"], by_id["C8"]["status"]], ["confirmed", "confirmed"])
            self.assertEqual(second["next_actions"], [])

    def test_readback_verification_failure_stays_pending_and_retry_sends_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = TransferReviewAPI()
            api.drop_next_post_storage = True
            snapshot = write_snapshot(root, [comment("C1", "Текст для проверки", 1, "Согласовано")])

            code, first = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, first)
            self.assertFalse(first["ok"])
            self.assertEqual(first["error"]["code"], "transfer_review_partial")
            self.assertEqual(
                first["summary"],
                {"Согласовано": 1, "Опубликовано": 0, "Подтверждено": 0, "Ожидают повтора": 1, "Дубликатов": 0},
            )
            self.assertEqual(first["rows"][0]["status"], "pending_retry")
            self.assertEqual(first["rows"][0]["error_code"], "readback_verification_failed")
            self.assertEqual(first["readback_verified"], 0)
            self.assertEqual(len(api.discussions), 0)

            code, second = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, second)
            self.assertEqual(
                second["summary"],
                {"Согласовано": 1, "Опубликовано": 1, "Подтверждено": 1, "Ожидают повтора": 0, "Дубликатов": 0},
            )
            self.assertEqual(second["posted_this_run"], 1)
            self.assertEqual(len(api.posted_bodies), 2)
            self.assertEqual(len(api.discussions), 1)

    def test_bridge_argv_stages_input_snapshot_and_passes_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            cfg = {
                "lenovo_python": sys.executable,
                "lenovo_checkout": "C:/tools/task-runner",
                "shared_dell_dir": str(root / "dell-share"),
                "shared_lenovo_dir": "C:/bridge/share",
            }
            staged: list[Path] = []
            argv, script = build_lenovo_argv(
                "transfer-review",
                {
                    "pr": 27,
                    "plan": False,
                    "apply": True,
                    "url": MR_URL,
                    "expected_sha": SHA_A,
                    "input_file": str(snapshot),
                },
                cfg,
                "op-transfer-001",
                staged_out=staged,
            )
            self.assertTrue(script.endswith("scripts/t-gitlab.py") or script.endswith("scripts\\t-gitlab.py"))
            self.assertIn("--pr", argv)
            self.assertEqual(argv[argv.index("--pr") + 1], "27")
            self.assertIn("--apply", argv)
            self.assertIn("--expected-sha", argv)
            self.assertIn("--input-file", argv)
            remote_input = argv[argv.index("--input-file") + 1]
            self.assertTrue(remote_input.startswith("C:/bridge/share/t-gitlab-staging/"))
            self.assertEqual(len(staged), 1)
            self.assertEqual(staged[0].read_bytes(), snapshot.read_bytes())

    def _direct_apply_params(self, snapshot: Path) -> dict:
        return {
            "pr": 27, "repo": None, "plan": False, "apply": True, "url": None,
            "input_file": str(snapshot), "expected_sha": None,
            "input_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        }

    def test_apply_fails_before_writes_when_auto_lock_occupied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}
        ):
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            api = TransferReviewAPI()
            with auto_lock.mr_lock(MR_URL, manual=False) as locked:
                self.assertTrue(locked)
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                     "--op-id", "op-lock-blocked", *common(root)],
                    api,
                )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "mr_lock_unavailable")
            self.assertEqual(api.post_attempts, 0)
            self.assertIsNone(StateStore(root / "state").get_operation("op-lock-blocked"))

    def test_overlapping_applies_serialize_on_manual_lock_and_post_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(tmp) / "locks")}
        ):
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            api = IdentityAPI()
            post_started = threading.Event()
            release_post = threading.Event()

            def hold_post() -> None:
                post_started.set()
                if not release_post.wait(timeout=5):
                    raise AssertionError("POST hold timed out")

            api.on_post = hold_post
            client = GitLabClient(runner=api)
            results: dict[int, tuple[dict, int]] = {}
            errors: list[BaseException] = []

            def run_worker(index: int, op_id: str) -> None:
                try:
                    results[index] = execute_transfer_review(
                        "transfer-review", self._direct_apply_params(snapshot), client,
                        StateStore(root / "state"), op_id, "lenovo-local",
                    )
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            first = threading.Thread(target=run_worker, args=(0, "op-parallel-a"))
            second = threading.Thread(target=run_worker, args=(1, "op-parallel-b"))
            try:
                first.start()
                self.assertTrue(post_started.wait(timeout=5))
                second.start()
                time.sleep(0.1)
                self.assertEqual(api.post_attempts, 0)
                self.assertTrue(second.is_alive())
            finally:
                release_post.set()
                first.join(timeout=10)
                second.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(api.post_attempts, 1)
            self.assertEqual(api.successful_posts, 1)
            first_result, first_code = results[0]
            second_result, second_code = results[1]
            self.assertEqual(first_code, EXIT_OK, first_result)
            self.assertEqual(second_code, EXIT_OK, second_result)
            self.assertEqual(first_result["posted_this_run"], 1)
            self.assertEqual(second_result["posted_this_run"], 0)
            self.assertEqual(second_result["rows"][0]["action"], "already_published")

    def test_partial_retry_pins_explicit_destination_and_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker_url = MR_URL.replace("/27", "/26")
            snapshot = write_snapshot(
                root,
                [comment("C1", "Первый", 1, "Согласовано"), comment("C2", "Второй", 2, "Согласовано")],
                mr_url=marker_url,
                expected_sha=SHA_B,
            )
            api = TransferReviewAPI()
            api.fail_post_at = 2
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                 "--url", MR_URL, "--expected-sha", SHA_A, *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            action = out["next_actions"][0]
            command = action["command"]
            self.assertNotIn("<original-snapshot>", command)
            self.assertNotIn("--op-id", command)
            self.assertIn("--url " + MR_URL, command)
            self.assertIn("--expected-sha " + SHA_A, command)
            digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            self.assertIn("--input-sha256 " + digest, command)
            self.assertEqual(action["args"]["url"], MR_URL)
            self.assertEqual(action["args"]["expected_sha"], SHA_A)
            self.assertEqual(Path(action["args"]["input_file"]).resolve(), snapshot.resolve())
            self.assertEqual(action["args"]["input_sha256"], digest)
            tokens = shlex.split(command)
            self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
            api.fail_post_at = None
            attempts = api.post_attempts
            code2, out2 = cli([*tokens[1:], *common(root)], api)
            self.assertEqual(code2, EXIT_OK, out2)
            self.assertEqual(api.post_attempts - attempts, 1)
            self.assertEqual(api.successful_posts, 2)
            self.assertEqual(len(api.discussions), 2)
            self.assertEqual(out2["posted_this_run"], 1)

    def test_partial_retry_roundtrips_file_only_and_file_with_repo(self) -> None:
        for name, extra in (("file_only", []), ("file_with_repo", ["--repo", "org/svc"])):
            with self.subTest(variant=name), tempfile.TemporaryDirectory() as tmp, patch(
                "t_gitlab.transfer_review_input.subprocess.run",
                side_effect=AssertionError("live gh read during file retry"),
            ):
                root = Path(tmp)
                snapshot = write_snapshot(
                    root,
                    [comment("C1", "Первый", 1, "Согласовано"), comment("C2", "Второй", 2, "Согласовано")],
                )
                api = TransferReviewAPI()
                api.fail_post_at = 2
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                     *extra, *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
                action = out["next_actions"][0]
                command = action["command"]
                self.assertNotIn("<original-snapshot>", command)
                self.assertNotIn("--op-id", command)
                tokens = shlex.split(command)
                self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
                self.assertIn("--input-file", tokens)
                self.assertEqual(Path(tokens[tokens.index("--input-file") + 1]).resolve(), snapshot.resolve())
                digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
                self.assertIn("--input-sha256", tokens)
                self.assertEqual(tokens[tokens.index("--input-sha256") + 1], digest)
                self.assertEqual(action["args"]["input_sha256"], digest)
                if name == "file_with_repo":
                    self.assertIn("--repo", tokens)
                    self.assertEqual(tokens[tokens.index("--repo") + 1], "org/svc")
                    self.assertEqual(action["args"]["repo"], "org/svc")
                else:
                    self.assertNotIn("--repo", tokens)
                    self.assertNotIn("repo", action["args"])
                api.fail_post_at = None
                attempts = api.post_attempts
                code2, out2 = cli([*tokens[1:], *common(root)], api)
                self.assertEqual(code2, EXIT_OK, out2)
                self.assertEqual(api.post_attempts - attempts, 1)
                self.assertEqual(api.successful_posts, 2)
                self.assertEqual(len(api.discussions), 2)
                self.assertEqual(out2["posted_this_run"], 1)

    def test_retry_action_retains_live_source_mode_for_staged_bridge_params(self) -> None:
        snapshot = {"pr": 27, "mr_url": MR_URL, "expected_sha": SHA_A, "source": "live-github"}
        action = _next_action_retry(
            {"pr": 27, "repo": "org/svc", "input_file": "R:/share/t-gitlab-staging/live.json",
             "input_sha256": "a" * 64},
            snapshot,
        )
        self.assertIn("--repo org/svc", action["command"])
        self.assertNotIn("--input-file", action["command"])
        self.assertNotIn("--input-sha256", action["command"])
        self.assertEqual(action["args"]["repo"], "org/svc")
        self.assertNotIn("input_file", action["args"])
        self.assertEqual(action["args"]["url"], MR_URL)
        self.assertEqual(action["args"]["expected_sha"], SHA_A)

    def test_validate_transfer_review_replay_includes_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, out = cli(
                ["validate", "--target-command", "transfer-review", "--repo", "org/app",
                 "--pr", "27", "--apply", *common(root)]
            )
            self.assertEqual(code, EXIT_OK, out)
            action = out["next_actions"][0]
            self.assertEqual(action["args"]["repo"], "org/app")
            self.assertTrue(action["args"]["apply"])
            self.assertIn("--repo org/app", action["command"])
            tokens = shlex.split(action["command"])
            self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
            parsed = _build_parser(command="transfer-review").parse_args(tokens[1:])
            replayed = extract_and_validate_params("transfer-review", parsed)
            self.assertEqual(replayed["repo"], "org/app")
            self.assertEqual(replayed["pr"], 27)
            self.assertTrue(replayed["apply"])


if __name__ == "__main__":
    unittest.main()
