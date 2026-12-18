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


class Item3DiscussionScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)

    def test_none_scope_skips_sync_and_summary_reports_skipped(self) -> None:
        ws = self.ws
        set_mr(ws, discussions=[{"id": "d1", "notes": [
            {"id": 301, "body": "must not be mirrored"}]}])
        map_path = ws.root / "discussions-map.json"
        proc, receipt, state, _, _ = refresh_round(
            ws, discussions="none", map_path=map_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["verdict"], "refreshed")
        summary = receipt["summary"]
        self.assertEqual(summary["discussionsMode"], "none")
        self.assertTrue(summary["discussionsSkipped"])
        for field in ("openDiscussions", "openNotes", "outdatedCopies",
                      "localPreserved", "actions", "pendingActions"):
            self.assertIsNone(summary[field], field)
        self.assertIn("пропущено (--discussions none)", summary["table"])
        self.assertEqual(github_comments(ws), {})
        self.assertFalse(map_path.exists())
        gh = read_json(ws.github_state)
        self.assertEqual(len(gh["prs"]), 1)
        self.assertEqual(state["jobId"], None)

    def test_request_scope_echo_is_required(self) -> None:
        base = {"mode": "refresh", "discussions": "open",
                "includeDiscussions": True}
        self.assertEqual(guards.refresh_request_scope(base), "open")
        self.assertEqual(guards.refresh_request_scope(
            {"mode": "refresh", "discussions": "review",
             "includeDiscussions": True}), "review")
        self.assertEqual(guards.refresh_request_scope(
            {"mode": "refresh", "discussions": "none",
             "includeDiscussions": False}), "none")
        self.assertIsNone(guards.refresh_request_scope({"mode": "open"}))
        for bad in [
            {"mode": "refresh"},
            {"mode": "refresh", "discussions": "open",
             "includeDiscussions": False},
            {"mode": "refresh", "discussions": "none",
             "includeDiscussions": True},
            {"mode": "refresh", "discussions": "review",
             "includeDiscussions": 1},
            {"mode": "open", "discussions": "open",
             "includeDiscussions": True},
            {"mode": "open", "includeDiscussions": True},
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(Stop) as caught:
                    guards.refresh_request_scope(bad)
                self.assertEqual(caught.exception.reason,
                                 "request-malformed")

    def test_malformed_or_mismatched_sealed_export_refuses_before_writes(self) -> None:
        ws = self.ws
        map_path = ws.root / "guard-map.json"
        map_path.write_bytes(
            b'{"version":"mirror-mr-discussion-map/1","entities":[]}\n')
        base_export = {
            "schema": "mirror-mr-export/1", "token": "0123456789abcdef",
            "mrUrl": MR_URL, "mrIid": MR_IID, "status": "opened",
            "title": "Add the feature", "description": "Review this change.",
            "draft": False, "sourceBranch": FEATURE_BRANCH,
            "targetBranch": BASE_BRANCH, "sourceSha": ws.feature,
            "targetSha": ws.base, "mergeBase": ws.base,
            "ancestry": "connected",
        }
        cases = [
            ("open", {}, "old exporter without mode"),
            ("open", {"discussionsMode": "review", "discussions": []},
             "review mode for open request"),
            ("review", {"discussionsMode": "open", "discussions": []},
             "open mode for review request"),
            ("open", {"discussionsMode": "open"}, "missing array"),
            ("open", {"discussionsMode": "open", "discussions": {}},
             "non-array discussions"),
            ("none", {"discussionsMode": "none", "discussions": []},
             "none mode carrying discussions"),
        ]
        for index, (expected_mode, extra, label) in enumerate(cases):
            with self.subTest(label=label):
                exported = dict(base_export, **extra)
                github_calls: list[str] = []

                class RecordingGithub:
                    def __getattr__(self, name):
                        def call(*args, **kwargs):
                            github_calls.append(name)
                            raise AssertionError(
                                f"GitHub call {name} after malformed export")
                        return call

                state_path = ws.root / f"guard-state-{index}.json"
                receipt_path = ws.root / f"guard-receipt-{index}.json"
                if state_path.exists():
                    state_path.unlink()
                if receipt_path.exists():
                    receipt_path.unlink()
                map_before = map_path.read_bytes()
                argv = ["--queue", str(ws.queue), "--key-file", str(ws.key),
                        "--job-id", "0" * 32, "--shared", str(ws.shared),
                        "--mirror-dir", str(ws.mirror),
                        "--mapping-file", str(ws.mapping),
                        "--mr-url", MR_URL, "--state", str(state_path),
                        "--receipt", str(receipt_path),
                        "--discussion-map", str(map_path),
                        "--discussions", expected_mode,
                        "--github-dir", str(TESTS_DIR)]
                fake_github = RecordingGithub()
                out, err = io.StringIO(), io.StringIO()
                with patch.multiple(
                        refresh,
                        load_github=lambda _dir: fake_github,
                        load_bridge=lambda *a, **k: object(),
                        read_key=lambda *a, **k: b"k",
                        verify_mirror_job=lambda *a, **k: {},
                        fetch_verified=lambda *a, **k: {},
                        verify_payload=lambda payload, job: exported):
                    with contextlib.redirect_stdout(out), \
                            contextlib.redirect_stderr(err):
                        code = refresh.main(argv)
                self.assertEqual(code, 1, err.getvalue())
                receipt = read_json(receipt_path)
                self.assertEqual(receipt["verdict"], "mismatch")
                self.assertEqual(receipt["reason"], "export-malformed")
                self.assertEqual(github_calls, [])
                self.assertFalse(state_path.exists())
                self.assertEqual(map_path.read_bytes(), map_before)


class Item8PathAliasTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)

    def test_cli_rejects_aliases_inside_mirror_and_duplicate_outputs(self) -> None:
        ws = self.ws
        sibling = ws.root / "sibling"
        sibling.mkdir()

        # Lexical sibling/../mirror path must be refused before submission.
        aliased_state = (ws.root / "sibling" / ".." / ws.mirror.name
                         / "state.json")
        cmd = cli_command(ws, aliased_state, ws.root / "receipt.json")
        before_state = {p: p.read_bytes() for p in
                        (ws.mapping, ws.github_state, ws.gitlab_state)}
        proc = run(cmd, env=ws.env())
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("outside the mirror", proc.stderr)
        self.assertFalse((ws.mirror / "state.json").exists())
        self.assertEqual(queue_job_files(ws), [])
        for path, data in before_state.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse((ws.root / "receipt.json").exists())

        # Receipt equal to the discussion map, including a .. alias spelling.
        shared_map = ws.root / "shared-map.json"
        shared_map.write_bytes(b"map-sentinel\n")
        alias = ws.root / "alias"
        alias.mkdir()
        for receipt in (shared_map, alias / ".." / shared_map.name):
            with self.subTest(receipt=receipt):
                cmd = cli_command(ws, ws.root / "state.json", receipt,
                                  map_path=shared_map)
                proc = run(cmd, env=ws.env())
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("distinct", proc.stderr)
                self.assertEqual(shared_map.read_bytes(), b"map-sentinel\n")
                self.assertEqual(queue_job_files(ws), [])
                self.assertFalse((ws.root / "state.json").exists())

    def test_cli_rejects_derived_command_request_and_import_path_aliases(self) -> None:
        ws = self.ws
        token = "0123456789abcdef"
        state_path = ws.root / "derive-state.json"
        derived_command = ws.root / f"mirror-refresh-command-{token}.txt"
        derived_request = ws.shared / f"mirror-request-{token}.json"
        for label, receipt in (("command", derived_command),
                               ("request", derived_request)):
            with self.subTest(label=label):
                cmd = cli_command(ws, state_path, receipt,
                                  extra=["--token", token])
                proc = run(cmd, env=ws.env())
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("distinct", proc.stderr)
                self.assertFalse(derived_command.exists())
                self.assertFalse(derived_request.exists())
                self.assertFalse(state_path.exists())
                self.assertEqual(queue_job_files(ws), [])

        # With a saved job id, the derived import-state path cannot alias receipt.
        job_id = "a" * 32
        state_path.write_text(json.dumps({
            "schema": "mirror-mr-refresh-cli/1", "mrUrl": MR_URL,
            "jobId": job_id, "token": token, "discussions": "open"}) + "\n",
            encoding="utf-8")
        derived_import = state_path.parent / (
            f"{state_path.stem}.import-{job_id}.json")
        derived_import.write_bytes(b"import-sentinel\n")
        proc = run(cli_command(ws, state_path, derived_import), env=ws.env())
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("distinct", proc.stderr)
        self.assertEqual(derived_import.read_bytes(), b"import-sentinel\n")
        self.assertEqual(queue_job_files(ws), [])

    def test_importer_rejects_path_aliases_before_any_effect(self) -> None:
        ws = self.ws
        map_path = ws.root / "importer-map.json"
        map_bytes = (
            b'{"version":"mirror-mr-discussion-map/1","entities":[]}\n')
        map_path.write_bytes(map_bytes)
        sibling = ws.root / "sibling"
        sibling.mkdir()
        inside_state = (ws.root / "sibling" / ".." / ws.mirror.name
                        / "state.json")
        alias_state = ws.root / "alias-state.json"
        alias_state.write_bytes(b"state-sentinel\n")
        alias_map = ws.root / "alias-receipt.json"
        alias_map.write_bytes(b"alias-map-sentinel\n")
        cases = [
            (inside_state, ws.root / "receipt-1.json", map_path, map_bytes),
            (alias_state, ws.root / "alias-dir" / ".." / "alias-state.json",
             map_path, map_bytes),
            (ws.root / "state-3.json", alias_map, alias_map,
             b"alias-map-sentinel\n"),
        ]
        (ws.root / "alias-dir").mkdir()
        for state, receipt, map_arg, expected_map in cases:
            with self.subTest(state=state, receipt=receipt):
                argv = ["--queue", str(ws.queue), "--key-file", str(ws.key),
                        "--job-id", "b" * 32, "--shared", str(ws.shared),
                        "--mirror-dir", str(ws.mirror),
                        "--mapping-file", str(ws.mapping),
                        "--mr-url", MR_URL, "--state", str(state),
                        "--receipt", str(receipt),
                        "--discussion-map", str(map_arg),
                        "--discussions", "open"]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(err):
                    code = refresh.main(argv)
                self.assertEqual(code, 2, err.getvalue())
                self.assertIn("usage", err.getvalue())
                self.assertEqual(map_arg.read_bytes(), expected_map)
                self.assertFalse((ws.mirror / "state.json").exists())
                self.assertFalse(ws.root.joinpath("receipt-1.json").exists())
                self.assertEqual(alias_state.read_bytes(), b"state-sentinel\n")
                self.assertEqual(queue_job_files(ws), [])



if __name__ == "__main__":
    raise SystemExit(unittest.main())
