from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from transfer_review_fakes import MR_URL, SHA_A, SHA_B, TransferReviewAPI, cli, comment, common, write_snapshot
from t_gitlab.models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION
from t_gitlab.state import StateStore


def note_discussion(did: str, nid: int, body: str, *, path: str = "src/app.py", line: int = 1,
                    author: str = "reviewer-dev", author_id: int | None = 9, head_sha: str = SHA_A) -> dict:
    author_obj: dict = {"username": author, **({} if author_id is None else {"id": author_id})}
    return {"id": did, "notes": [{"id": nid, "system": False, "body": body, "author": author_obj, "position": {
        "position_type": "text", "new_path": path, "old_path": path, "new_line": line, "head_sha": head_sha}}]}


class IdentityAPI(TransferReviewAPI):
    """Transfer-review fake with inspectable reads, mutable actor, and post hooks."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.calls: list[tuple[str, str]] = []
        self.user = self.post_author = {"id": 9, "username": "reviewer-dev"}
        self.user_queue: list[dict] | None = None
        self.discussions_once: list[dict] | None = None
        self.on_post = self.after_post = None
        self.individual_author = self.individual_author_id = self.individual_head_sha = None

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        self.calls.append((method, path))
        if path == "/user":
            if self.user_queue:
                user = self.user_queue.pop(0) if len(self.user_queue) > 1 else self.user_queue[0]
            else:
                user = self.user
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(user), stderr="")
        if "/discussions?" in path and method == "GET" and self.discussions_once is not None:
            rows = self.discussions_once if "&page=1" in path else []
            self.discussions_once = None
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if path.endswith("/discussions") and method == "POST":
            if self.on_post is not None:
                self.on_post()
            proc = super().__call__(argv, **kwargs)
            if proc.returncode == 0 and self.post_author != {"id": 9, "username": "reviewer-dev"}:
                self.discussions[-1]["notes"][0]["author"] = dict(self.post_author)
            if self.after_post is not None:
                self.after_post(self)
            return proc
        if "/discussions/" in path and method == "GET":
            did = path.rsplit("/", 1)[-1]
            if self.individual_author is not None or self.individual_author_id is not None or self.individual_head_sha is not None:
                found = next((d for d in self.discussions if d.get("id") == did), {})
                copied = copy.deepcopy(found)
                for note in copied.get("notes", []):
                    if self.individual_author is not None:
                        note.setdefault("author", {})["username"] = self.individual_author
                    if self.individual_author_id is not None:
                        note.setdefault("author", {})["id"] = self.individual_author_id
                    if self.individual_head_sha is not None and isinstance(note.get("position"), dict):
                        note["position"]["head_sha"] = self.individual_head_sha
                self.readback_calls += 1
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(copied), stderr="")
        return super().__call__(argv, **kwargs)


def seed_operation(root: Path, snapshot: Path, rows: list[dict], *, op_id: str = "op-resume",
                   destination: str = MR_URL, actor_id: int = 9, params_url: str = MR_URL) -> None:
    store = StateStore(root / "state")
    pre_write = {
        "destination": destination, "mr_url": destination, "approved_rows": rows, "expected_sha": SHA_A,
        "actor": "reviewer-dev", "actor_id": actor_id, "baseline_complete": True,
    }
    params = {"pr": 27, "plan": False, "apply": True, "url": params_url,
              "input_file": str(snapshot), "expected_sha": SHA_A}
    store.upsert_operation(op_id, {"command": "transfer-review", "mode": "lenovo-local", "params": params, "pre_write": pre_write, "status": "unknown"})


class TransferReviewIdentityTests(unittest.TestCase):
    def test_duplicate_snapshot_ids_rejected_before_any_api_read_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(
                root,
                [comment("C2", "A", 1, "Согласовано"), comment("C1", "B", 2, "Согласовано"),
                 comment("C2", "C", 3, "Согласовано"), comment("C1", "D", 4, "Согласовано")],
            )
            for action in ("--plan", "--apply"):
                api = IdentityAPI()
                code, out = cli(
                    ["transfer-review", "--pr", "27", action, "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_INVALID, out)
                self.assertEqual(out["error"]["code"], "transfer_input_invalid")
                self.assertEqual(out["error"]["details"]["duplicate_ids"], ["C1", "C2"])
                self.assertEqual(api.calls, [])

    def test_final_send_set_revalidates_content_after_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "See https://github.com/org/repo/pull/27#discussion_r1"
            api = IdentityAPI(discussions=[note_discussion("d-old", 55, body)])
            api.discussions_once = api.discussions
            api.discussions = []
            snapshot = write_snapshot(root, [comment("C1", body, 1, "Согласовано")])
            code, out = cli(["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)], api)
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_rejected")
            self.assertIn("after rescan", out["error"]["message"])
            self.assertEqual(out["error"]["details"]["rejected"][0]["issues"][0]["reason"], "github_link")
            self.assertEqual(api.post_attempts, 0)

    def test_final_send_set_revalidates_freshness_after_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.discussions_once = [note_discussion("d-old", 56, "Текст", line=99)]
            snapshot = write_snapshot(root, [comment("C1", "Текст", 99, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_BLOCKED, out)
            self.assertEqual(out["error"]["code"], "transfer_review_line_drift")
            self.assertEqual(out["error"]["details"]["comment"], "C1")
            self.assertEqual(api.post_attempts, 0)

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

    def test_final_readback_rejects_wrong_note_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()

            def after_post(api: IdentityAPI) -> None:
                api.discussions[-1]["notes"][0]["position"]["head_sha"] = SHA_B
                api.individual_head_sha = SHA_A

            api.after_post = after_post
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            row = out["rows"][0]
            self.assertFalse(row["confirmed"])
            self.assertEqual(row["error_code"], "readback_sha_mismatch")

    def test_plan_and_apply_duplicate_check_requires_same_actor_and_sha(self) -> None:
        cases = {
            "other_actor_current_sha": {"author": "other-user", "author_id": 10, "head_sha": SHA_A},
            "same_actor_prior_sha": {"author": "reviewer-dev", "author_id": 9, "head_sha": SHA_B},
            "other_actor_prior_sha": {"author": "other-user", "author_id": 10, "head_sha": SHA_B},
        }
        for name, note_kwargs in cases.items():
            for mode in ("--plan", "--apply"):
                with self.subTest(case=name, mode=mode), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    api = IdentityAPI(discussions=[note_discussion("d-old", 510, "Текст", **note_kwargs)])
                    snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
                    code, out = cli(
                        ["transfer-review", "--pr", "27", mode, "--input-file", str(snapshot), *common(root)],
                        api,
                    )
                    self.assertEqual(code, EXIT_OK, out)
                    row = out["rows"][0]
                    self.assertNotEqual(row["action"], "already_published")
                    if mode == "--plan":
                        self.assertEqual(row["action"], "transfer_verbatim")
                        self.assertEqual(row["existing_note_ids"], [])
                        self.assertEqual(api.post_attempts, 0)
                    else:
                        self.assertEqual(row["status"], "confirmed")
                        self.assertTrue(row["confirmed"])
                        self.assertEqual(api.post_attempts, 1)
                        self.assertEqual(out["duplicates"], 0)

    def test_duplicate_check_without_identity_evidence_is_unverified(self) -> None:
        cases = ("missing_note_sha", "missing_note_author_id", "missing_expected_sha")
        for name in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                note = note_discussion("d-old", 520, "Текст")
                if name == "missing_note_sha":
                    note["notes"][0]["position"].pop("head_sha")
                elif name == "missing_note_author_id":
                    note["notes"][0]["author"].pop("id")
                api = IdentityAPI(discussions=[note])
                expected_sha = None if name == "missing_expected_sha" else SHA_A
                snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")], expected_sha=expected_sha)
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                    api,
                )
                self.assertEqual(code, EXIT_OK, out)
                self.assertEqual(out["rows"][0]["action"], "transfer_verbatim", out)
                self.assertEqual(out["rows"][0]["existing_note_ids"], [])
                self.assertEqual(api.post_attempts, 0)

    def test_final_mr_revision_drift_makes_result_not_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            api.after_post = lambda api: setattr(api, "head_sha", SHA_B)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertFalse(out["ok"])
            self.assertFalse(out["rows"][0]["confirmed"])
            self.assertEqual(out["rows"][0]["error_code"], "transfer_review_sha_drift")
            self.assertTrue(any(e["error_code"] == "transfer_review_sha_drift" for e in out["errors"]))

    def test_frozen_rows_and_destination_persisted_before_first_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            captured: list[dict] = []

            def inspect_state() -> None:
                path = root / "state" / "t-gitlab-state.json"
                record = json.loads(path.read_text(encoding="utf-8"))["operations"]["op-freeze"]
                captured.append({"record_mr_url": record.get("mr_url"), "pre_write": record.get("pre_write")})

            api.on_post = inspect_state
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано"), comment("C2", "Без ответа", 2, None)])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--apply", "--input-file", str(snapshot), "--op-id", "op-freeze", *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["record_mr_url"], MR_URL)
            pre = captured[0]["pre_write"]
            self.assertEqual(pre["destination"], MR_URL)
            self.assertEqual(pre["expected_sha"], SHA_A)
            self.assertEqual(pre["actor"], "reviewer-dev")
            self.assertEqual(pre["actor_id"], 9)
            self.assertTrue(pre["baseline_complete"])
            self.assertEqual(pre["approved_rows"],
                [{"comment": "C1", "action": "transfer_verbatim", "body": "Текст", "path": "src/app.py", "new_line": 1}])

    def test_resume_uses_frozen_rows_for_changed_truncated_and_empty_input(self) -> None:
        rows = [
            {"comment": "C1", "action": "transfer_verbatim", "body": "Первый", "path": "src/app.py", "new_line": 1},
            {"comment": "C2", "action": "transfer_verbatim", "body": "Второй", "path": "src/app.py", "new_line": 2},
        ]
        for mode in ("changed", "truncated", "empty"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                snapshot = write_snapshot(root, [comment("C1", "Первый", 1, "Согласовано")])
                seed_operation(root, snapshot, rows)
                api = IdentityAPI(discussions=[note_discussion("d1", 101, "Первый", line=1),
                                                note_discussion("d2", 102, "Второй", line=2)])
                if mode == "changed":
                    write_snapshot(root, [comment("OTHER", "Другой", 8, "Согласовано")])
                elif mode == "truncated":
                    snapshot.write_text('{"schema": ', encoding="utf-8")
                else:
                    snapshot.write_text("", encoding="utf-8")
                code, out = cli(["resume", "--op-id", "op-resume", *common(root)], api)
                self.assertEqual(code, EXIT_OK, out)
                self.assertTrue(out["ok"])
                self.assertTrue(out["reconciled"])
                self.assertEqual(out["confirmed"], 2)
                self.assertEqual(out["pending_retry"], 0)

    def test_resume_rejects_author_id_and_revision_mismatches(self) -> None:
        rows = [{"comment": "C1", "action": "transfer_verbatim", "body": "Текст", "path": "src/app.py", "new_line": 1}]
        cases = [
            ("author", [note_discussion("d1", 201, "Текст", author_id=10)],
             {"id": 9, "username": "reviewer-dev"}, "transfer_review_reconcile_author_mismatch"),
            ("revision", [note_discussion("d1", 202, "Текст", head_sha=SHA_B)],
             {"id": 9, "username": "reviewer-dev"}, "transfer_review_reconcile_revision_mismatch"),
            ("actor", [note_discussion("d1", 203, "Текст")],
             {"id": 10, "username": "reviewer-dev"}, "transfer_review_reconcile_actor_mismatch"),
            ("moved_head", [note_discussion("d1", 204, "Текст")],
             {"id": 9, "username": "reviewer-dev"}, "transfer_review_reconcile_incomplete"),
        ]
        for name, discussions, user, expected in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
                seed_operation(root, snapshot, rows)
                api = IdentityAPI(discussions=discussions)
                api.user = user
                api.head_sha = SHA_B if name == "moved_head" else SHA_A
                code, out = cli(["resume", "--op-id", "op-resume", *common(root)], api)
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
                self.assertFalse(out["ok"])
                self.assertEqual(out["error"]["code"], expected)
                if name == "author":
                    self.assertEqual(out["error"]["details"]["author_mismatch_comment_ids"], ["C1"])
                if name == "revision":
                    self.assertEqual(out["error"]["details"]["revision_mismatch_comment_ids"], ["C1"])
                if name == "moved_head":
                    self.assertEqual(out["error"]["details"]["cause"], "transfer_review_sha_drift")

    def test_resume_rejects_frozen_destination_conflict_and_incomplete_rows(self) -> None:
        rows = [{"comment": "C1", "action": "transfer_verbatim", "body": "Текст", "path": "src/app.py", "new_line": 1}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            other_url = MR_URL.replace("/27", "/28")
            seed_operation(root, snapshot, rows, params_url=other_url)
            api = IdentityAPI(discussions=[note_discussion("d1", 301, "Текст")])
            code, out = cli(["resume", "--op-id", "op-resume", *common(root)], api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(out["error"]["code"], "transfer_review_reconcile_destination_mismatch")

            seed_operation(root, snapshot, rows, op_id="op-incomplete")
            api = IdentityAPI(discussions=[])
            code, out = cli(["resume", "--op-id", "op-incomplete", *common(root)], api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(out["error"]["code"], "transfer_review_reconcile_incomplete")
            self.assertEqual(out["error"]["details"]["missing_comment_ids"], ["C1"])

    def test_duplicate_keys_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = write_snapshot(root, [comment("C1", "x", 1, "rewrite", edited_body="y", path="a"),
                                          comment("C2", "y", 1, "approve", path="./a")])
            api = IdentityAPI()
            code, out = cli(["transfer-review", "--pr", "27", "--apply", "--input-file", str(snap), *common(root)], api)
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(api.post_attempts, 0)

    def test_one_to_one_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [{"comment": c, "action": "transfer_verbatim", "body": "T", "path": p, "new_line": 1}
                    for c, p in (("C1", "a"), ("C2", "./a"))]
            snap = write_snapshot(root, [comment("C1", "T", 1, "approve")])
            seed_operation(root, snap, rows)
            api = IdentityAPI(discussions=[note_discussion("d1", 401, "T")])
            code, out = cli(["resume", "--op-id", "op-resume", *common(root)], api)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
            self.assertEqual(out["error"]["details"]["missing_comment_ids"], ["C1", "C2"])
            self.assertEqual(out["error"]["details"]["confirmed"], 0)


if __name__ == "__main__":
    unittest.main()
