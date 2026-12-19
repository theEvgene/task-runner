"""Offline live-input and Dell bridge-staging tests for `transfer-review`."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from transfer_review_fakes import MR_URL, SHA_A, SHA_B, cli, comment, common, write_snapshot
from t_gitlab.bridge_stage import build_lenovo_argv
from t_gitlab.cli import main
from t_gitlab.models import EXIT_INVALID, EXIT_OK, TGitlabError
from t_gitlab.transfer_review_input import (
    load_review_input,
    prepare_bridge_transfer_input,
    snapshot_json,
)


def _meta(*, author: str = "owner", body: str | None = None, head: str = SHA_A) -> dict:
    return {
        "number": 27,
        "url": "https://github.com/org/svc/pull/27",
        "body": f"Mirror of {MR_URL}" if body is None else body,
        "headRefOid": head,
        "author": {"login": author},
    }


def _comment(
    cid: int,
    *,
    line: int | None = 2,
    side: str = "RIGHT",
    commit: str = SHA_A,
    body: str = "Исходный комментарий",
    diff_hunk: str | None = "@@ -0,0 +1,3 @@\n+one\n+two\n+three\n",
    **extra,
) -> dict:
    row = {
        "id": cid,
        "body": body,
        "path": "src/app.py",
        "line": line,
        "original_line": 2,
        "side": side,
        "commit_id": commit,
        "user": {"login": "reviewer-dev", "type": "User"},
    }
    if diff_hunk is not None:
        row["diff_hunk"] = diff_hunk
    row.update(extra)
    return row


def _reply(cid: int, parent: int, login: str, body: str, created: str) -> dict:
    return {
        "id": cid,
        "in_reply_to_id": parent,
        "body": body,
        "created_at": created,
        "user": {"login": login, "type": "User"},
    }


class LiveGitHubInputTests(unittest.TestCase):
    def _load(self, meta: dict, pages: list[list[dict]]) -> tuple[dict, list[list[str]]]:
        calls: list[list[str]] = []
        responses = [json.dumps(meta, ensure_ascii=False), json.dumps(pages, ensure_ascii=False)]

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            index = 0 if len(calls) == 1 else 1
            return CompletedProcess(cmd, 0, stdout=responses[index].encode("utf-8"), stderr=b"")

        with patch("t_gitlab.transfer_review_input.subprocess.run", side_effect=fake_run):
            snapshot = load_review_input({"pr": 27, "repo": "org/svc"})
        return snapshot, calls

    def test_live_adapter_call_trace_trusted_author_and_position_fields(self) -> None:
        pages = [
            [
                _comment(101),
                _reply(201, 101, "owner", "Согласовано", "2026-12-15T10:00:00Z"),
            ],
            [
                _reply(202, 101, "other-human", "Убери", "2026-12-15T11:00:00Z"),
                _comment(102, line=3, body="Второй"),
            ],
        ]
        snapshot, calls = self._load(_meta(), pages)
        self.assertEqual(
            calls,
            [
                ["gh", "pr", "view", "27", "--repo", "org/svc", "--json", "number,url,body,headRefOid,author"],
                ["gh", "api", "--paginate", "--slurp", "repos/org/svc/pulls/27/comments"],
            ],
        )
        self.assertEqual(snapshot["expected_sha"], SHA_A)
        self.assertEqual(snapshot["mr_url"], MR_URL)
        first = snapshot["comments"][0]
        self.assertEqual(first["github_id"], 101)
        self.assertEqual(first["response"], "Согласовано")
        self.assertEqual(first["decision_author"], "owner")
        self.assertEqual(first["commit_id"], SHA_A)
        self.assertEqual(first["expected_sha"], SHA_A)
        self.assertEqual(first["side"], "RIGHT")
        self.assertEqual(first["line_text"], "two")
        self.assertEqual(snapshot["comments"][1]["response"], None)

    def test_untrusted_human_reply_cannot_authorize_transfer(self) -> None:
        pages = [[_comment(101), _reply(201, 101, "other-human", "Согласовано", "2026-12-15T10:00:00Z")]]
        snapshot, _ = self._load(_meta(), pages)
        self.assertIsNone(snapshot["comments"][0]["response"])
        self.assertIsNone(snapshot["comments"][0]["decision_author"])

    def test_outdated_null_line_never_falls_back_to_original_line(self) -> None:
        pages = [[_comment(101, line=None)]]
        with self.assertRaises(TGitlabError) as ctx:
            self._load(_meta(), pages)
        self.assertEqual(ctx.exception.code, "transfer_input_invalid")
        self.assertIn("outdated", str(ctx.exception).lower())
        self.assertIn("original_line", str(ctx.exception))

    def test_left_side_stale_commit_and_duplicate_ids_are_rejected(self) -> None:
        cases = [
            ("left", [_comment(101, side="LEFT")], "RIGHT"),
            ("stale", [_comment(101, commit=SHA_B)], "revision"),
            ("duplicate", [_comment(101), _comment(101)], "Duplicate"),
        ]
        for name, raw, needle in cases:
            with self.subTest(name=name):
                with self.assertRaises(TGitlabError) as ctx:
                    self._load(_meta(), [raw])
                self.assertEqual(ctx.exception.code, "transfer_input_invalid")
                self.assertIn(needle, str(ctx.exception))

    def test_diff_hunk_must_contain_current_right_side_line(self) -> None:
        pages = [[_comment(101, line=9, diff_hunk="@@ -0,0 +1,3 @@\n+one\n+two\n+three\n")]]
        with self.assertRaises(TGitlabError) as ctx:
            self._load(_meta(), pages)
        self.assertEqual(ctx.exception.code, "transfer_input_invalid")
        self.assertIn("RIGHT-side", str(ctx.exception))


class SnapshotValidationTests(unittest.TestCase):
    def test_snapshot_normalizes_commit_and_side_and_rejects_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = write_snapshot(
                root,
                [comment("C1", "Текст", 2, "Согласовано", commit_id=SHA_A, side="RIGHT")],
            )
            loaded = load_review_input({"pr": 27, "input_file": str(snap)})
            row = loaded["comments"][0]
            self.assertEqual(row["commit_id"], SHA_A)
            self.assertEqual(row["expected_sha"], SHA_A)
            self.assertEqual(row["side"], "RIGHT")

            dup = write_snapshot(
                root,
                [comment("C1", "A", 2, "Согласовано"), comment("C1", "B", 3, "Согласовано")],
                name="dup.json",
            )
            with self.assertRaises(TGitlabError) as ctx:
                load_review_input({"pr": 27, "input_file": str(dup)})
            self.assertEqual(ctx.exception.code, "transfer_input_invalid")
            self.assertIn("Duplicate", str(ctx.exception))

    def test_snapshot_rejects_outdated_line_and_left_side(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = write_snapshot(
                root,
                [
                    {
                        "id": "C1",
                        "body": "Текст",
                        "path": "src/app.py",
                        "line": None,
                        "original_line": 2,
                        "response": "Согласовано",
                    }
                ],
                name="stale.json",
            )
            with self.assertRaises(TGitlabError) as ctx:
                load_review_input({"pr": 27, "input_file": str(stale)})
            self.assertEqual(ctx.exception.code, "transfer_input_invalid")
            self.assertIn("original_line", str(ctx.exception))

            left = write_snapshot(
                root,
                [comment("C1", "Текст", 2, "Согласовано", side="LEFT")],
                name="left.json",
            )
            with self.assertRaises(TGitlabError) as ctx:
                load_review_input({"pr": 27, "input_file": str(left)})
            self.assertEqual(ctx.exception.code, "transfer_input_invalid")
            self.assertIn("RIGHT", str(ctx.exception))


class BridgeTransferLiveInputTests(unittest.TestCase):
    def test_bridge_preparation_stages_live_snapshot_and_builds_lenovo_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {
                "shared_dell_dir": str(root / "share"),
                "shared_lenovo_dir": "R:/share",
                "lenovo_checkout": r"R:\repo",
                "lenovo_python": "python",
            }
            meta = _meta()
            comments = [[_comment(101), _reply(201, 101, "owner", "Согласовано", "2026-12-15T10:00:00Z")]]
            responses = [json.dumps(meta, ensure_ascii=False), json.dumps(comments, ensure_ascii=False)]
            with patch(
                "t_gitlab.transfer_review_input.subprocess.run",
                side_effect=[CompletedProcess([], 0, r.encode("utf-8"), b"") for r in responses],
            ):
                params = prepare_bridge_transfer_input(
                    {"pr": 27, "repo": "org/svc", "plan": True, "apply": False, "url": None, "input_file": None, "expected_sha": None},
                    cfg=cfg,
                    op_id="liveop1",
                )
            dell_path = Path(params["input_file_dell"])
            self.assertEqual(params["input_file"], f"R:/share/t-gitlab-staging/{dell_path.name}")
            original = dell_path.read_bytes()
            with patch("t_gitlab.transfer_review_input.load_review_input", return_value={"pr": 27, "comments": []}):
                changed = prepare_bridge_transfer_input({"pr": 27}, cfg=cfg, op_id="liveop1")
            self.assertNotEqual(changed["input_file"], params["input_file"])
            self.assertEqual(dell_path.read_bytes(), original)
            self.assertTrue(params["input_file_prestaged"])
            self.assertEqual(Path(params["input_file_dell"]), dell_path)
            staged = json.loads(dell_path.read_text(encoding="utf-8"))
            self.assertEqual(staged["pr"], 27)
            self.assertEqual(staged["expected_sha"], SHA_A)
            self.assertEqual(staged["mr_url"], MR_URL)
            self.assertEqual(staged["comments"][0]["response"], "Согласовано")
            self.assertEqual(staged["comments"][0]["commit_id"], SHA_A)
            self.assertEqual(staged["comments"][0]["side"], "RIGHT")
            self.assertEqual(json.loads(snapshot_json(load_review_input({"pr": 27, "input_file": str(dell_path)})))["comments"][0]["response"], "Согласовано")

            staged_out: list[Path] = []
            argv, _ = build_lenovo_argv("transfer-review", params, cfg, "liveop1", staged_out=staged_out)
            self.assertIn("--input-file", argv)
            self.assertEqual(argv[argv.index("--input-file") + 1], params["input_file"])
            self.assertIn(dell_path, staged_out)
            self.assertIn("--repo", argv)
            self.assertEqual(argv[argv.index("--repo") + 1], "org/svc")

    def test_bridge_cli_stages_snapshot_before_execute_via_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = [
                "transfer-review",
                "--pr", "27",
                "--repo", "org/svc",
                "--plan",
                "--mode", "bridge",
                "--op-id", "livecli1",
                "--queue", str(root / "queue"),
                "--key-file", str(root / "key"),
                "--lenovo-python", "python",
                "--lenovo-checkout", r"R:\repo",
                "--shared-dell-dir", str(root / "share"),
                "--shared-lenovo-dir", "R:/share",
                "--state-dir", str(root / "state"),
                "--log-file", str(root / "log.jsonl"),
            ]
            meta = _meta()
            comments = [[_comment(101), _reply(201, 101, "owner", "Согласовано", "2026-12-15T10:00:00Z")]]
            responses = [json.dumps(meta, ensure_ascii=False), json.dumps(comments, ensure_ascii=False)]
            captured: dict = {}

            def fake_bridge(**kwargs):
                captured.update(kwargs)
                return {"schema": "t-gitlab/1", "ok": True, "planned": True, "job_id": "a" * 32}, 0

            with patch(
                "t_gitlab.transfer_review_input.subprocess.run",
                side_effect=[CompletedProcess([], 0, r.encode("utf-8"), b"") for r in responses],
            ) as run, patch("t_gitlab.cli.execute_via_bridge", side_effect=fake_bridge), redirect_stdout(io.StringIO()):
                code = main(args)
            self.assertEqual(code, 0)
            self.assertEqual(run.call_count, 2)
            params = captured["params"]
            self.assertTrue(params["input_file_prestaged"])
            self.assertEqual(params["input_file"], f"R:/share/t-gitlab-staging/{Path(params['input_file_dell']).name}")
            self.assertTrue(Path(params["input_file_dell"]).is_file())

    def test_live_cli_requires_explicit_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = [
                "transfer-review",
                "--pr", "27",
                "--plan",
                *common(root),
            ]
            with patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("must not submit")), redirect_stdout(io.StringIO()):
                code = main(args)
            self.assertEqual(code, EXIT_INVALID)


class TransferReviewPlanTransportTests(unittest.TestCase):
    def test_auto_plan_without_bridge_config_fails_closed_even_with_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            sources = {"live_repo": ["--repo", "org/svc"], "input_file": ["--input-file", str(snapshot)]}
            for source_name, source_args in sources.items():
                for mode_args in ([], ["--mode", "auto"], ["--mode", "bridge"]):
                    with self.subTest(source=source_name, mode=mode_args), patch(
                        "t_gitlab.cli.execute_via_bridge",
                        side_effect=AssertionError("must not submit"),
                    ), patch(
                        "t_gitlab.transfer_review_input.subprocess.run",
                        side_effect=AssertionError("must not read gh"),
                    ):
                        code, out = cli(
                            ["transfer-review", "--pr", "27", "--plan", *source_args, *mode_args,
                             "--config", str(root / "missing.json"),
                             "--state-dir", str(root / "state"),
                             "--log-file", str(root / "log.jsonl")]
                        )
                        self.assertEqual(code, EXIT_INVALID, out)
                        self.assertEqual(out["error"]["code"], "bridge_config_missing")

    def test_configured_auto_plan_dispatches_to_bridge_and_input_file_only_replaces_github(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            cfg_args = [
                "--queue", str(root / "queue"), "--key-file", str(root / "key"),
                "--lenovo-python", "python", "--lenovo-checkout", r"R:\repo",
                "--shared-dell-dir", str(root / "dell-share"), "--shared-lenovo-dir", "R:/share",
            ]
            captured: dict = {}

            def fake_bridge(**kwargs):
                captured.update(kwargs)
                return {"schema": "t-gitlab/1", "ok": True, "planned": True, "job_id": "a" * 32}, EXIT_OK

            with patch("t_gitlab.cli.execute_via_bridge", side_effect=fake_bridge), patch(
                "t_gitlab.transfer_review_input.subprocess.run",
                side_effect=AssertionError("file plan must not read live GitHub"),
            ):
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--plan", "--mode", "auto",
                     "--input-file", str(snapshot), *cfg_args,
                     "--state-dir", str(root / "state"),
                     "--log-file", str(root / "log.jsonl")]
                )
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(captured["command"], "transfer-review")
            self.assertEqual(Path(captured["params"]["input_file"]).resolve(), snapshot.resolve())
            self.assertTrue(captured["params"]["plan"])

    def test_auto_plan_with_input_file_requires_shared_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            cfg_args = [
                "--queue", str(root / "queue"), "--key-file", str(root / "key"),
                "--lenovo-python", "python", "--lenovo-checkout", r"R:\repo",
            ]
            with patch("t_gitlab.bridge_runner._load_key_checked", return_value=b"key"), patch(
                "t_gitlab.transfer_review_input.subprocess.run",
                side_effect=AssertionError("file plan must not read live GitHub"),
            ):
                code, out = cli(
                    ["transfer-review", "--pr", "27", "--plan", "--mode", "auto",
                     "--input-file", str(snapshot), *cfg_args,
                     "--state-dir", str(root / "state"),
                     "--log-file", str(root / "log.jsonl")]
                )
            self.assertEqual(code, EXIT_INVALID, out)
            self.assertEqual(out["error"]["code"], "shared_dir_required")

    def test_local_plan_reads_live_gitlab_identity_and_discussions_without_posting(self) -> None:
        from test_transfer_review_identity import IdentityAPI

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = IdentityAPI()
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            code, out = cli(
                ["transfer-review", "--pr", "27", "--plan", "--input-file", str(snapshot), *common(root)],
                api,
            )
            self.assertEqual(code, EXIT_OK, out)
            self.assertTrue(out["planned"])
            self.assertEqual(api.post_attempts, 0)
            self.assertTrue(api.calls)
            self.assertTrue(all(method == "GET" for method, _path in api.calls))
            self.assertTrue(any(path == "/user" for _method, path in api.calls))
            self.assertTrue(any("/discussions?" in path for _method, path in api.calls))


if __name__ == "__main__":
    unittest.main()
