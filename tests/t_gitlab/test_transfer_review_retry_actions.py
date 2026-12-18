"""Offline retry-action binding and round-trip tests for `t-gitlab transfer-review`."""

from __future__ import annotations

import hashlib
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from transfer_review_fakes import MR_URL, SHA_A, SHA_B, TransferReviewAPI, cli, comment, common, write_snapshot
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION
from t_gitlab.transfer_review_retry import _next_action_retry
from t_gitlab.transfer_review_rules import format_summary_report


class TransferReviewRetryActionTests(unittest.TestCase):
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
            self.assertEqual(action["kind"], "retry")
            self.assertNotIn("<original-snapshot>", command)
            self.assertIn("--op-id " + out["op_id"], command)
            self.assertIn("--url " + MR_URL, command)
            self.assertIn("--expected-sha " + SHA_A, command)
            digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            self.assertIn("--input-sha256 " + digest, command)
            self.assertEqual(action["args"]["op_id"], out["op_id"])
            self.assertEqual(action["args"]["url"], MR_URL)
            self.assertEqual(action["args"]["expected_sha"], SHA_A)
            self.assertEqual(Path(action["args"]["input_file"]).resolve(), snapshot.resolve())
            self.assertEqual(action["args"]["input_sha256"], digest)
            tokens = shlex.split(command)
            self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
            self.assertEqual(tokens[tokens.index("--op-id") + 1], out["op_id"])
            self.assertEqual(tokens[tokens.index("--url") + 1], MR_URL)
            self.assertEqual(tokens[tokens.index("--expected-sha") + 1], SHA_A)
            self.assertEqual(
                api.post_paths,
                ["/projects/org%2Fsvc/merge_requests/27/discussions"] * 2,
            )
            api.fail_post_at = None
            attempts = api.post_attempts
            code2, out2 = cli([*tokens[1:], *common(root)], api)
            self.assertEqual(code2, EXIT_OK, out2)
            self.assertEqual(out2["op_id"], out["op_id"])
            self.assertEqual(api.post_attempts - attempts, 1)
            self.assertEqual(api.successful_posts, 2)
            self.assertEqual(len(api.discussions), 2)
            self.assertEqual(out2["posted_this_run"], 1)
            self.assertEqual(len(api.post_paths), 3)
            self.assertTrue(all(path == "/projects/org%2Fsvc/merge_requests/27/discussions" for path in api.post_paths))

    def test_partial_retry_override_targets_same_sha_mr_not_marker_mr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker_url = MR_URL.replace("/27", "/26")
            snapshot = write_snapshot(
                root,
                [comment("C1", "Первый", 1, "Согласовано"), comment("C2", "Второй", 2, "Согласовано")],
                mr_url=marker_url,
                expected_sha=SHA_A,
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
            self.assertEqual(action["kind"], "retry")
            tokens = shlex.split(action["command"])
            self.assertEqual(tokens[tokens.index("--url") + 1], MR_URL)
            self.assertEqual(tokens[tokens.index("--expected-sha") + 1], SHA_A)
            self.assertEqual(tokens[tokens.index("--op-id") + 1], out["op_id"])
            self.assertEqual(
                api.post_paths,
                ["/projects/org%2Fsvc/merge_requests/27/discussions"] * 2,
            )
            api.fail_post_at = None
            attempts = api.post_attempts
            code2, out2 = cli([*tokens[1:], *common(root)], api)
            self.assertEqual(code2, EXIT_OK, out2)
            self.assertEqual(out2["op_id"], out["op_id"])
            self.assertEqual(api.post_attempts - attempts, 1)
            self.assertEqual(len(api.post_paths), 3)
            self.assertTrue(all(path == "/projects/org%2Fsvc/merge_requests/27/discussions" for path in api.post_paths))
            self.assertFalse(any("/merge_requests/26" in path for path in api.post_paths))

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
                self.assertEqual(action["kind"], "retry")
                self.assertNotIn("<original-snapshot>", command)
                self.assertIn("--op-id " + out["op_id"], command)
                self.assertEqual(action["args"]["op_id"], out["op_id"])
                self.assertEqual(action["args"]["url"], MR_URL)
                self.assertEqual(action["args"]["expected_sha"], SHA_A)
                tokens = shlex.split(command)
                self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
                self.assertEqual(tokens[tokens.index("--op-id") + 1], out["op_id"])
                self.assertEqual(tokens[tokens.index("--url") + 1], MR_URL)
                self.assertEqual(tokens[tokens.index("--expected-sha") + 1], SHA_A)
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
                self.assertEqual(out2["op_id"], out["op_id"])
                self.assertEqual(api.post_attempts - attempts, 1)
                self.assertEqual(api.successful_posts, 2)
                self.assertEqual(len(api.discussions), 2)
                self.assertEqual(out2["posted_this_run"], 1)
                self.assertTrue(all("/merge_requests/27/" in path for path in api.post_paths))

    def test_retry_action_retains_live_source_mode_for_staged_bridge_params(self) -> None:
        snapshot = {"pr": 27, "mr_url": MR_URL, "expected_sha": SHA_A, "source": "live-github"}
        action = _next_action_retry(
            {"pr": 27, "repo": "org/svc", "input_file": "R:/share/t-gitlab-staging/live.json",
             "input_sha256": "a" * 64},
            snapshot,
            op_id="op-staged-live",
        )
        self.assertEqual(action["kind"], "retry")
        self.assertIn("--op-id op-staged-live", action["command"])
        self.assertIn("--repo org/svc", action["command"])
        self.assertNotIn("--input-file", action["command"])
        self.assertNotIn("--input-sha256", action["command"])
        self.assertEqual(action["args"]["op_id"], "op-staged-live")
        self.assertEqual(action["args"]["repo"], "org/svc")
        self.assertNotIn("input_file", action["args"])
        self.assertEqual(action["args"]["url"], MR_URL)
        self.assertEqual(action["args"]["expected_sha"], SHA_A)

    def test_retry_action_falls_back_to_read_only_resume_when_binding_unavailable(self) -> None:
        live_snapshot = {"pr": 27, "mr_url": MR_URL, "expected_sha": SHA_A, "source": "live-github"}
        live_cases = [
            ("missing-repo", {"pr": 27, "url": MR_URL, "expected_sha": SHA_A}, live_snapshot, "op-no-repo"),
            ("missing-op-id", {"pr": 27, "repo": "org/svc"}, live_snapshot, None),
            ("missing-url", {"pr": 27, "repo": "org/svc", "expected_sha": SHA_A},
             {**live_snapshot, "mr_url": None}, "op-no-url"),
            ("missing-sha", {"pr": 27, "repo": "org/svc", "url": MR_URL},
             {**live_snapshot, "expected_sha": None}, "op-no-sha"),
        ]
        for name, params, snapshot, op_id in live_cases:
            with self.subTest(case=name):
                action = _next_action_retry(params, snapshot, op_id=op_id)
                self.assertEqual(action["kind"], "resume")
                if op_id:
                    self.assertEqual(action["command"], f"t-gitlab resume --op-id {op_id}")
                    self.assertEqual(action["args"], {"op_id": op_id})
                self.assertNotIn("--apply", action["command"])
                self.assertNotIn("--url", action["command"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot_path = write_snapshot(root, [comment("C1", "Первый", 1, "Согласовано")])
            digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
            file_snapshot = {"pr": 27, "mr_url": MR_URL, "expected_sha": SHA_A, "source": "input-file"}
            missing_path = root / "missing.json"
            cases = [
                ("missing-file", {"pr": 27, "input_file": str(missing_path), "input_sha256": digest}),
                ("digest-mismatch", {"pr": 27, "input_file": str(snapshot_path), "input_sha256": "0" * 64}),
            ]
            for name, params in cases:
                with self.subTest(case=name):
                    action = _next_action_retry(params, file_snapshot, op_id="op-file-resume")
                    self.assertEqual(action["kind"], "resume")
                    self.assertEqual(action["command"], "t-gitlab resume --op-id op-file-resume")
                    self.assertEqual(action["args"], {"op_id": "op-file-resume"})
                    self.assertNotIn("--input-file", action["command"])


class TransferReviewPartialRetryApplyTests(unittest.TestCase):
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
