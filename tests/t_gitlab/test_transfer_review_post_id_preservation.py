"""Regressions for preserving known POST IDs across a failed first readback."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from transfer_review_fakes import TransferReviewAPI, cli, comment, common, write_snapshot
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION
from t_gitlab.state import StateStore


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


class PartialPostIdAPI(FirstReadbackAPI):
    """Transfer-review fake whose POST reply exposes only one of the two IDs."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.post_reply_only: str | None = None

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        if path.endswith("/discussions") and method == "POST":
            proc = super().__call__(argv, **kwargs)
            if proc.returncode == 0 and self.post_reply_only is not None:
                payload = json.loads(proc.stdout)
                if self.post_reply_only == "discussion-only":
                    for note in payload.get("notes") or []:
                        if isinstance(note, dict):
                            note.pop("id", None)
                elif self.post_reply_only == "note-only":
                    payload.pop("id", None)
                else:
                    raise AssertionError(self.post_reply_only)
                proc = subprocess.CompletedProcess(
                    proc.args, proc.returncode, stdout=json.dumps(payload), stderr=proc.stderr
                )
            return proc
        return super().__call__(argv, **kwargs)


class TransferReviewPostIdPreservationTests(unittest.TestCase):
    def _partial_ids(self, mode: str) -> dict[str, Any]:
        return {
            "note_id": 11 if mode == "note-only" else None,
            "discussion_id": "d-11" if mode == "discussion-only" else None,
        }

    def test_partial_post_id_original_matches_on_final_scan(self) -> None:
        for mode in ("discussion-only", "note-only"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                api = PartialPostIdAPI()
                api.post_reply_only = mode
                api.next_note_id = 10  # The POST creates note 11 in discussion d-11.
                snapshot = write_snapshot(root, [comment("C1", "Approved comment body", 1, "approved")])
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_OK, out)
                self.assertTrue(out["ok"])
                row = out["rows"][0]
                self.assertTrue(row["confirmed"])
                self.assertEqual(row["status"], "confirmed")
                self.assertEqual(row["note_id"], 11)
                self.assertEqual(row["discussion_id"], "d-11")
                self.assertEqual(out["duplicates"], 0)
                self.assertEqual(out["posted_this_run"], 1)
                self.assertEqual(out["errors"], [])
                self.assertNotIn("error_code", row)
                self.assertEqual(api.post_attempts, 1)

    def test_partial_post_id_substitute_stays_pending_on_final_scan_and_retry(self) -> None:
        for mode in ("discussion-only", "note-only"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                api = PartialPostIdAPI()
                api.post_reply_only = mode
                api.next_note_id = 10  # The POST creates note 11 in discussion d-11.
                original: dict[str, Any] = {}
                partial = self._partial_ids(mode)

                def replace_posted_note(api: PartialPostIdAPI) -> None:
                    posted = copy.deepcopy(api.discussions[-1])
                    self.assertEqual(posted["notes"][0]["id"], 11)
                    original["discussion"] = posted
                    replacement = copy.deepcopy(posted)
                    replacement["id"] = "d-22"
                    replacement["notes"][0]["id"] = 22
                    api.discussions[:] = [replacement]

                api.after_post = replace_posted_note
                snapshot = write_snapshot(root, [comment("C1", "Approved comment body", 1, "approved")])
                apply_cmd = ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                             "--op-id", "op-preserve", *common(root)]

                def assert_pending_substitute(label: str) -> None:
                    code, out = cli(apply_cmd, api)
                    self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (mode, label, out))
                    self.assertFalse(out["ok"], (mode, label, out))
                    self.assertIn("rows", out, (mode, label, out))
                    row = out["rows"][0]
                    self.assertFalse(row["confirmed"], (mode, label, out))
                    self.assertEqual(row["status"], "pending_retry", (mode, label, out))
                    self.assertEqual(row["note_id"], partial["note_id"], (mode, label, out))
                    self.assertEqual(row["discussion_id"], partial["discussion_id"], (mode, label, out))
                    self.assertEqual(out["duplicates"], 0, (mode, label, out))
                    self.assertEqual(api.post_attempts, 1, (mode, label, out))
                    self.assertEqual(len(api.discussions), 1, (mode, label, out))

                assert_pending_substitute("final-scan")
                assert_pending_substitute("retry")

                api.discussions[:] = [copy.deepcopy(original["discussion"])]
                code, out = cli(apply_cmd, api)
                self.assertEqual(code, EXIT_OK, (mode, out))
                self.assertTrue(out["ok"], (mode, out))
                row = out["rows"][0]
                self.assertTrue(row["confirmed"], (mode, out))
                self.assertEqual(row["note_id"], 11, (mode, out))
                self.assertEqual(row["discussion_id"], "d-11", (mode, out))
                self.assertEqual(out["duplicates"], 0, (mode, out))
                self.assertEqual(out["posted_this_run"], 0, (mode, out))
                self.assertEqual(out["errors"], [], (mode, out))
                self.assertEqual(api.post_attempts, 1, (mode, out))

    def test_partial_post_id_substitute_stays_pending_on_resume_until_original_matches(self) -> None:
        for mode in ("discussion-only", "note-only"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                api = PartialPostIdAPI()
                api.post_reply_only = mode
                api.next_note_id = 10
                original: dict[str, Any] = {}
                partial = self._partial_ids(mode)

                def replace_posted_note(api: PartialPostIdAPI) -> None:
                    posted = copy.deepcopy(api.discussions[-1])
                    original["discussion"] = posted
                    replacement = copy.deepcopy(posted)
                    replacement["id"] = "d-22"
                    replacement["notes"][0]["id"] = 22
                    api.discussions[:] = [replacement]

                api.after_post = replace_posted_note
                snapshot = write_snapshot(root, [comment("C1", "Approved comment body", 1, "approved")])
                apply_cmd = ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                             "--op-id", "op-preserve", *common(root)]
                resume_cmd = ["resume", "--op-id", "op-preserve", *common(root)]

                code, out = cli(apply_cmd, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (mode, out))
                row = out["rows"][0]
                self.assertEqual(row["note_id"], partial["note_id"], (mode, out))
                self.assertEqual(row["discussion_id"], partial["discussion_id"], (mode, out))
                self.assertEqual(api.post_attempts, 1, (mode, out))

                record = StateStore(root / "state").get_operation("op-preserve") or {}
                reconcile_file = root / "reconcile.json"
                reconcile_file.write_text(json.dumps({
                    "op_id": "op-preserve",
                    "command": "transfer-review",
                    "params": record["params"],
                    "pre_write": record.get("pre_write") or {},
                }), encoding="utf-8")
                remote_resume_cmd = ["resume", "--op-id", "op-preserve",
                                     "--reconcile-file", str(reconcile_file), *common(root)]

                code, out = cli(resume_cmd, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (mode, out))
                self.assertFalse(out["ok"], (mode, out))
                code, out = cli(remote_resume_cmd, api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (mode, out))
                self.assertFalse(out["ok"], (mode, out))
                self.assertEqual(api.post_attempts, 1, (mode, out))
                self.assertEqual(len(api.discussions), 1, (mode, out))

                api.discussions[:] = [copy.deepcopy(original["discussion"])]
                code, out = cli(remote_resume_cmd, api)
                self.assertEqual(code, EXIT_OK, (mode, out))
                self.assertTrue(out["ok"], (mode, out))
                self.assertTrue(out["verified"], (mode, out))
                self.assertEqual(out["confirmed"], 1, (mode, out))
                self.assertEqual(out["pending_retry"], 0, (mode, out))
                self.assertEqual(api.post_attempts, 1, (mode, out))
                self.assertEqual(len(api.discussions), 1, (mode, out))

                code, out = cli(resume_cmd, api)
                self.assertEqual(code, EXIT_OK, (mode, out))
                self.assertTrue(out["ok"], (mode, out))
                self.assertTrue(out["verified"], (mode, out))
                self.assertEqual(out["confirmed"], 1, (mode, out))
                self.assertEqual(out["pending_retry"], 0, (mode, out))
                self.assertEqual(api.post_attempts, 1, (mode, out))
                self.assertEqual(len(api.discussions), 1, (mode, out))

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

    def test_apply_resume_cycles_require_saved_pair_for_substituted_absent_and_restored_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FirstReadbackAPI()
            api.next_note_id = 10  # The POST creates note 11.
            original_note: dict[str, Any] = {}

            def replace_posted_note(api: FirstReadbackAPI) -> None:
                original = copy.deepcopy(api.discussions[-1])
                self.assertEqual(original["notes"][0]["id"], 11)
                original_note["original"] = original
                replacement = copy.deepcopy(original)
                replacement["id"] = "d-22"
                replacement["notes"][0]["id"] = 22
                api.discussions[:] = [replacement]

            api.after_post = replace_posted_note
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            apply_cmd = ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot),
                         "--op-id", "op-preserve", *common(root)]
            resume_cmd = ["resume", "--op-id", "op-preserve", *common(root)]

            code, out = cli(apply_cmd, api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(out["rows"][0]["note_id"], 11)
            self.assertEqual(out["rows"][0]["discussion_id"], "d-11")
            self.assertEqual(api.post_attempts, 1)

            def assert_pending_cycle(label: str) -> None:
                for command in (apply_cmd, resume_cmd, apply_cmd, resume_cmd):
                    code, out = cli(command, api)
                    self.assertEqual(code, EXIT_UNKNOWN_MUTATION, (label, command[0], out))
                    if command is apply_cmd:
                        row = out["rows"][0]
                        self.assertFalse(row["confirmed"], (label, out))
                        self.assertEqual(row["status"], "pending_retry", (label, out))
                        self.assertEqual(row["note_id"], 11, (label, out))
                        self.assertEqual(row["discussion_id"], "d-11", (label, out))
                        self.assertEqual(out["duplicates"], 0, (label, out))
                    self.assertEqual(api.post_attempts, 1, (label, command[0], out))

            # The substituted note 22/d-22 must not be accepted or reposted over.
            assert_pending_cycle("substituted")

            # A missing original note must stay pending without a duplicate POST.
            api.discussions[:] = []
            assert_pending_cycle("absent")

            # Restored original 11/d-11 confirms on both same-op apply and resume.
            api.discussions[:] = [copy.deepcopy(original_note["original"])]
            code, out = cli(apply_cmd, api)
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            row = out["rows"][0]
            self.assertTrue(row["confirmed"])
            self.assertEqual(row["note_id"], 11)
            self.assertEqual(row["discussion_id"], "d-11")
            self.assertEqual(out["duplicates"], 0)
            self.assertEqual(api.post_attempts, 1)

            code, out = cli(resume_cmd, api)
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["ok"])
            self.assertTrue(out["resumed"])
            self.assertEqual(out["rows"][0]["note_id"], 11)
            self.assertEqual(out["rows"][0]["discussion_id"], "d-11")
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
