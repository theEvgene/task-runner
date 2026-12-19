"""Offline regressions for consolidated mirror-mr review items 1, 2, 3, 8, 10, 12.

Everything here is hermetic: disposable git remotes, the signed queue
fixture, and in-process patched importer/export calls. No live service.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import (BASE_BRANCH, FEATURE_BRANCH, GITLAB_HOST,  # noqa: E402
                            MIRROR_REPO, MR_IID, MR_URL, PROJECT, Workspace,
                            fixture_worker_cwd, git, run)
from mirror_mr_common import Stop  # noqa: E402
import dell_mirror_refresh as refresh  # noqa: E402
import lenovo_mr_export as export  # noqa: E402
import mirror_mr_refresh_cli as refresh_cli_mod  # noqa: E402
import mirror_mr_refresh_guards as guards  # noqa: E402


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def set_mr(ws: Workspace, **changes) -> None:
    state = read_json(ws.gitlab_state)
    state["mrs"][str(MR_IID)].update(changes)
    write_json(ws.gitlab_state, state)


def github_comments(ws: Workspace) -> dict:
    state = read_json(ws.github_state)
    record = next(iter(state["prs"].values()))
    return record.get("comments") or {}


def cli_command(ws: Workspace, state_path: Path, receipt_path: Path, *,
                discussions: str = "open", map_path: Path | None = None,
                subcommand: str = "refresh", mode: str | None = None,
                extra: list[str] | None = None) -> list[str]:
    cmd = [sys.executable, str(SCRIPTS / "mirror_mr.py"), subcommand,
           "--mr", str(MR_IID),
           "--mapping-file", str(ws.mapping), "--shared", str(ws.shared),
           "--mirror-dir", str(ws.mirror), "--queue", str(ws.queue),
           "--key-file", str(ws.key),
           "--lenovo-checkout", fixture_worker_cwd(ws.lenovo),
           "--python", ws.python, "--lenovo-driver-dir", str(SCRIPTS),
           "--state", str(state_path), "--receipt", str(receipt_path),
           "--discussion-map",
           str(map_path or (ws.root / "discussions-map.json")),
           "--fetch-timeout", "0.4", "--poll", "0.05",
           "--github-dir", str(TESTS_DIR)]
    if subcommand == "discussions":
        cmd += ["--mode", mode or "open-only"]
    else:
        cmd += ["--discussions", discussions]
    if extra:
        cmd += extra
    return cmd


def refresh_cli(ws: Workspace, state_path: Path, receipt_path: Path, *,
                discussions: str = "open", map_path: Path | None = None):
    cmd = cli_command(ws, state_path, receipt_path,
                      discussions=discussions, map_path=map_path)
    proc = run(cmd, env=ws.env())
    receipt = read_json(receipt_path) if receipt_path.is_file() else None
    state = read_json(state_path) if state_path.is_file() else None
    return proc, receipt, state


def refresh_round(ws: Workspace, *, discussions: str = "open",
                  state_name: str = "refresh-state.json",
                  receipt_name: str = "refresh-receipt.json",
                  map_path: Path | None = None):
    state_path = ws.root / state_name
    receipt_path = ws.root / receipt_name
    proc, receipt, state = refresh_cli(
        ws, state_path, receipt_path, discussions=discussions,
        map_path=map_path)
    if proc.returncode == 3 and state and state.get("jobId"):
        ws.run_job(state["jobId"])
        proc, receipt, state = refresh_cli(
            ws, state_path, receipt_path, discussions=discussions,
            map_path=map_path)
    return proc, receipt, state, state_path, receipt_path


def queue_job_files(ws: Workspace) -> list[str]:
    root = ws.queue / "jobs"
    if not root.is_dir():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


class Item10PartialProgressTests(unittest.TestCase):
    def _partial(self, needle: str):
        ws = Workspace().build()
        self.addCleanup(ws.teardown)
        set_mr(ws, discussions=[
            {"id": "d1", "notes": [{"id": 101, "body": "first body"}]},
            {"id": "d2", "notes": [{"id": 102, "body": "second FAIL body"}]},
            {"id": "d3", "notes": [{"id": 103, "body": "third body"}]}])
        ws.extra_env["MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS"] = needle
        proc, receipt, state, _, _ = refresh_round(ws)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(receipt["verdict"], "unknown")
        self.assertEqual(receipt["reason"], "discussion-sync-partial")
        self.assertTrue(state["jobId"])
        return ws, receipt

    def test_failure_before_first_create_reports_confirmed_zero_and_pending_three(self) -> None:
        ws, receipt = self._partial("first body")
        summary = receipt["summary"]
        self.assertEqual(summary["openDiscussions"], 3)
        self.assertEqual(summary["openNotes"], 3)
        self.assertEqual(summary["outdatedCopies"], 0)
        self.assertEqual(summary["actions"]["create"], 0)
        self.assertEqual(summary["pendingActions"]["create"], 3)
        for name in ("add_reply", "update", "delete", "hide", "restore"):
            self.assertEqual(summary["actions"][name], 0)
            self.assertEqual(summary["pendingActions"][name], 0)
        self.assertEqual(summary["partialFailure"], "discussion-sync-partial")
        self.assertTrue(summary["needsReReview"])
        self.assertIn("Открытые обсуждения: 3", summary["table"])
        self.assertIn("Сообщения в них: 3", summary["table"])
        self.assertIn("Устаревшие копии: 0", summary["table"])
        self.assertIn("синхронизация прервана", summary["table"])
        self.assertEqual(github_comments(ws), {})

    def test_failure_after_one_create_reports_one_confirmed_and_two_pending(self) -> None:
        ws, receipt = self._partial("FAIL")
        summary = receipt["summary"]
        self.assertEqual(summary["openDiscussions"], 3)
        self.assertEqual(summary["openNotes"], 3)
        self.assertEqual(summary["outdatedCopies"], 0)
        self.assertEqual(summary["actions"]["create"], 1)
        self.assertEqual(summary["pendingActions"]["create"], 2)
        for name in ("add_reply", "update", "delete", "hide", "restore"):
            self.assertEqual(summary["actions"][name], 0)
            self.assertEqual(summary["pendingActions"][name], 0)
        self.assertEqual(summary["partialFailure"], "discussion-sync-partial")
        self.assertIn("Открытые обсуждения: 3", summary["table"])
        self.assertEqual(len(github_comments(ws)), 1)


class Item12MovedDuringDiscussionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)

    def test_final_discussion_page_head_change_refuses_and_removes_staged_artifacts(self) -> None:
        ws = self.ws
        token = "0123456789abcdef"
        request = ws.request(token=token, mode="refresh", discussions="open")
        request_path = Path(request["requestPath"])
        digest = hashlib.sha256(request_path.read_bytes()).hexdigest()
        state = {"pages": 0}
        first_page = [{"id": f"d-{i}", "notes": [
            {"id": i, "body": f"note {i}"}]} for i in range(1, 101)]

        def mutate_source() -> None:
            git("checkout", "-q", FEATURE_BRANCH, cwd=ws.lenovo)
            (ws.lenovo / "moved-during-export.txt").write_text(
                "moved\n", encoding="utf-8")
            git("add", "moved-during-export.txt", cwd=ws.lenovo)
            git("commit", "-qm", "move during export", cwd=ws.lenovo)
            git("push", "-q", "origin", FEATURE_BRANCH, cwd=ws.lenovo)
            new_sha = git("rev-parse", "--verify", FEATURE_BRANCH,
                          cwd=ws.lenovo)
            data = read_json(ws.gitlab_state)
            data["mrs"][str(MR_IID)]["source_sha"] = new_sha
            write_json(ws.gitlab_state, data)

        def transport(host: str, path: str):
            if path.split("?", 1)[0].endswith("/discussions"):
                page = parse_qs(urlsplit(path).query).get("page", [""])[0]
                state["pages"] += 1
                if page == "1":
                    return first_page
                if page == "2":
                    mutate_source()
                    return [{"id": "d-final", "notes": [
                        {"id": 1001, "body": "final page"}]}]
                raise AssertionError(f"unexpected discussions path: {path}")
            return export._fixture_transport(str(ws.gitlab_state))(host, path)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = export.main(["--request", str(request_path),
                                "--request-sha256", digest],
                               transport=transport)
        self.assertEqual(state["pages"], 2)
        self.assertEqual(code, 1, err.getvalue())
        result = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(result["reason"], "mr-moved", result)
        self.assertIn("sourceSha", result["detail"])
        self.assertFalse(
            (ws.shared / f"mirror-mr-{token}.bundle").exists())
        self.assertFalse(
            (ws.shared / f"mirror-mr-{token}.manifest.json").exists())

    def test_snapshot_guard_rejects_every_observable_change(self) -> None:
        base = {
            "status": "opened", "title": "title", "description": "desc",
            "draft": False, "sourceBranch": FEATURE_BRANCH,
            "targetBranch": BASE_BRANCH, "sourceSha": "a" * 40,
            "targetSha": "b" * 40, "fileLines": {"work.txt": ["base"]},
        }
        guards.require_same_snapshot(base, dict(base, observedAt="ignored"))
        changes = {
            "status": "merged", "title": "new title",
            "description": "new desc", "draft": True,
            "sourceBranch": "feature/other", "targetBranch": "release",
            "sourceSha": "c" * 40, "targetSha": "d" * 40,
            "fileLines": {"work.txt": ["changed"]},
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                moved = dict(base, **{field: value})
                with self.assertRaises(Stop) as caught:
                    guards.require_same_snapshot(base, moved)
                self.assertEqual(caught.exception.reason, "mr-moved")
                self.assertIn(field, caught.exception.detail)



if __name__ == "__main__":
    raise SystemExit(unittest.main())
