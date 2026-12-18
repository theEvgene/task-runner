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


class Item1MrSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mirror-item1-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.host_a, self.project_a = "gitlab-a.fixture.invalid", "group/a"
        self.host_b, self.project_b = "gitlab-b.fixture.invalid", "group/b"
        self.url_a = (f"https://{self.host_a}/{self.project_a}"
                      f"/-/merge_requests/{MR_IID}")
        self.url_b = (f"https://{self.host_b}/{self.project_b}"
                      f"/-/merge_requests/{MR_IID}")
        self.mapping = self.root / "mapping.json"
        write_json(self.mapping, {
            "version": "mirror-mapping/1",
            "mirrors": {
                f"{self.host_a}/{self.project_a}": "owner/mirror-a",
                f"{self.host_b}/{self.project_b}": "owner/mirror-b",
            }})
        self.state = self.root / "refresh-cli-state.json"
        write_json(self.state, {
            "schema": "mirror-mr-refresh-cli/1", "mrUrl": self.url_a,
            "jobId": None, "token": None, "discussions": "open"})

    def _args(self, **changes) -> argparse.Namespace:
        values = {"mr": str(MR_IID), "mr_url": None, "host": None,
                  "project": None, "mapping_file": str(self.mapping)}
        values.update(changes)
        return argparse.Namespace(**values)

    def test_explicit_mr_url_and_host_project_win_over_saved_state(self) -> None:
        resolved = refresh_cli_mod.resolve_url(
            self._args(mr_url=self.url_b), self.state)
        self.assertEqual(resolved, self.url_b)
        resolved = refresh_cli_mod.resolve_url(
            self._args(host=self.host_b, project=self.project_b),
            self.state)
        self.assertEqual(resolved, self.url_b)
        # --mr-url plus a matching --mr is still one explicit target.
        resolved = refresh_cli_mod.resolve_url(
            self._args(mr_url=self.url_b, mr=str(MR_IID)), self.state)
        self.assertEqual(resolved, self.url_b)
        # Saved URL by IID alone is only a fallback when no explicit selector.
        resolved = refresh_cli_mod.resolve_url(self._args(), self.state)
        self.assertEqual(resolved, self.url_a)

    def test_incomplete_or_conflicting_selectors_reject_before_submit(self) -> None:
        cases = [
            self._args(host=self.host_b),
            self._args(project=self.project_b),
            self._args(mr_url=self.url_b, host=self.host_b),
            self._args(mr_url=self.url_b, host=self.host_a,
                       project=self.project_a),
            self._args(mr_url=self.url_b, mr=str(MR_IID + 1)),
        ]
        for args in cases:
            with self.subTest(args=args):
                with self.assertRaises(Stop) as caught:
                    refresh_cli_mod.resolve_url(args, self.state)
                self.assertEqual(caught.exception.reason, "usage")
                self.assertEqual(caught.exception.code, 2)

    def test_two_mappings_without_selectors_reject_as_ambiguous(self) -> None:
        missing_state = self.root / "missing-state.json"
        with self.assertRaises(Stop) as caught:
            refresh_cli_mod.resolve_url(
                self._args(mr_url=None, host=None, project=None),
                missing_state)
        self.assertEqual(caught.exception.reason, "usage")
        self.assertEqual(caught.exception.code, 2)

    def test_cli_conflicting_saved_mr_refuses_before_queue_submission(self) -> None:
        mirror = self.root / "mirror-checkout"
        shared = self.root / "shared"
        mirror.mkdir()
        shared.mkdir()
        state_path = self.root / "state.json"
        receipt_path = self.root / "receipt.json"
        map_path = self.root / "map.json"
        before_state = self.state.read_bytes()
        cmd = [sys.executable, str(SCRIPTS / "mirror_mr.py"), "refresh",
               "--mr", str(MR_IID),
               "--host", self.host_b, "--project", self.project_b,
               "--mapping-file", str(self.mapping), "--shared", str(shared),
               "--mirror-dir", str(mirror), "--queue", str(self.root / "queue"),
               "--key-file", str(self.root / "key.bin"),
               "--lenovo-checkout", str(self.root / "lenovo"),
               "--python", sys.executable,
               "--lenovo-driver-dir", str(SCRIPTS),
               "--state", str(self.state), "--receipt", str(receipt_path),
               "--discussion-map", str(map_path),
               "--github-dir", str(TESTS_DIR)]
        proc = run(cmd, env={"PYTHONUTF8": "1"})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("state-mismatch", proc.stderr)
        self.assertEqual(self.state.read_bytes(), before_state)
        self.assertFalse(receipt_path.exists())
        self.assertFalse(map_path.exists())
        self.assertFalse((self.root / "queue" / "jobs").exists())


class Item2DestinationBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)

    def test_partial_resume_crossing_destinations_refuses_with_zero_writes(self) -> None:
        ws = self.ws
        set_mr(ws, discussions=[
            {"id": "ok", "notes": [{"id": 601, "body": "first ok"}]},
            {"id": "bad", "notes": [{"id": 602, "body": "FAIL_CROSS second"}]}])
        ws.extra_env["MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS"] = "FAIL_CROSS"
        proc, receipt, cli_state, state_path, receipt_path = refresh_round(ws)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(receipt["reason"], "discussion-sync-partial")
        job_id = cli_state["jobId"]
        self.assertTrue(job_id)
        import_state_path = state_path.parent / (
            f"{state_path.stem}.import-{job_id}.json")
        self.assertTrue(import_state_path.is_file())
        import_state = read_json(import_state_path)
        self.assertEqual(import_state["mirrorRepo"], MIRROR_REPO)
        self.assertTrue(import_state.get("prUrl"))

        # Repoint the mapping, the mirror clone origin, and the fixture GitHub
        # state to a second mirror repo that has a same-number PR record.
        new_repo = "owner/other-mirror"
        new_origin = ws.root / "github" / "owner" / "other-mirror.git"
        git("init", "-q", "--bare", "-b", BASE_BRANCH, str(new_origin))
        git("remote", "set-url", "origin", str(new_origin), cwd=ws.mirror)
        write_json(ws.mapping, {
            "version": "mirror-mapping/1",
            "mirrors": {f"{GITLAB_HOST}/{PROJECT}": new_repo}})
        gh = read_json(ws.github_state)
        original = next(iter(gh["prs"].values()))
        replacement = dict(
            original,
            url=f"https://github.fixture.invalid/{new_repo}/pull/1",
            body=f"Mirror of {MR_URL}\n\nSource: replacement\n")
        write_json(ws.github_state, {
            "repo": new_repo, "visibility": "private",
            "nextNumber": 2, "prs": {"1": replacement}})

        map_path = ws.root / "discussions-map.json"
        snapshot = {
            "github": ws.github_state.read_bytes(),
            "map": map_path.read_bytes(),
            "import_state": import_state_path.read_bytes(),
            "new_origin": git("ls-remote", "--heads", str(new_origin)),
            "old_origin": git("ls-remote", "--heads", str(ws.github_origin)),
        }
        ws.extra_env.pop("MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS", None)
        proc2, receipt2, cli_after = refresh_cli(
            ws, state_path, receipt_path)
        self.assertEqual(proc2.returncode, 1, proc2.stderr)
        self.assertEqual(receipt2["verdict"], "mismatch")
        self.assertEqual(receipt2["reason"], "state-mismatch")
        self.assertIn(MIRROR_REPO, receipt2["detail"])
        self.assertIn(new_repo, receipt2["detail"])
        self.assertEqual(ws.github_state.read_bytes(), snapshot["github"])
        self.assertEqual(map_path.read_bytes(), snapshot["map"])
        self.assertEqual(import_state_path.read_bytes(),
                         snapshot["import_state"])
        self.assertEqual(git("ls-remote", "--heads", str(new_origin)), "")
        self.assertEqual(git("ls-remote", "--heads", str(ws.github_origin)),
                         snapshot["old_origin"])
        self.assertIsNone(cli_after["jobId"])

    def test_saved_state_and_pr_destination_guards(self) -> None:
        valid_url = f"https://github.fixture.invalid/{MIRROR_REPO}/pull/1"
        good = {"mirrorRepo": MIRROR_REPO, "prUrl": valid_url, "prNumber": 1}
        self.assertEqual(guards.validate_saved_pr_state(good, MIRROR_REPO),
                         "github.fixture.invalid")
        bad_states = [
            {"mirrorRepo": "owner/old-mirror", "prUrl": valid_url,
             "prNumber": 1},
            {"prUrl": valid_url.replace("/pull/1", "/pull/2"),
             "prNumber": 1, "mirrorRepo": MIRROR_REPO},
            {"prUrl": valid_url.replace(MIRROR_REPO, "owner/old-mirror"),
             "prNumber": 1},
            {"prUrl": valid_url, "prNumber": 2},
            {"prUrl": valid_url, "prNumber": True},
            {"prUrl": valid_url},
            {"prNumber": 1},
        ]
        for state in bad_states:
            with self.subTest(state=state):
                with self.assertRaises(Stop) as caught:
                    guards.validate_saved_pr_state(state, MIRROR_REPO)
                self.assertEqual(caught.exception.reason, "state-mismatch")

        record = {"url": valid_url, "number": 1}
        self.assertEqual(guards.validate_pr_destination(
            record, MIRROR_REPO, expected_number=1,
            expected_host="github.fixture.invalid"), 1)
        for bad, kwargs in [
            ({"url": valid_url.replace(MIRROR_REPO, "owner/other"),
              "number": 1}, {}),
            ({"url": "https://other.fixture.invalid/"
              f"{MIRROR_REPO}/pull/1", "number": 1},
             {"expected_host": "github.fixture.invalid"}),
            ({"url": valid_url, "number": 2}, {}),
            ({"url": valid_url, "number": 2}, {"expected_number": 1}),
            ({"url": valid_url}, {}),
            ({"url": valid_url, "number": True}, {}),
            ({"url": "https://user@github.fixture.invalid/"
              f"{MIRROR_REPO}/pull/1", "number": 1}, {}),
            ({"url": f"http://github.fixture.invalid/{MIRROR_REPO}/pull/1",
              "number": 1}, {}),
        ]:
            with self.subTest(record=bad):
                with self.assertRaises(Stop) as caught:
                    guards.validate_pr_destination(
                        bad, MIRROR_REPO, **kwargs)
                self.assertEqual(caught.exception.reason, "pr-conflict")

        with self.assertRaises(Stop) as caught:
            guards.validate_map_pr(
                {"entities": [{"github_pr_number": 1,
                               "gitlab_mr_iid": MR_IID + 1}]},
                1, mr_iid=MR_IID)
        self.assertEqual(caught.exception.reason,
                         "discussion-map-mr-mismatch")
        with self.assertRaises(Stop) as caught:
            guards.validate_map_pr(
                {"entities": [{"github_pr_number": True}]}, 1)
        self.assertEqual(caught.exception.reason,
                         "discussion-map-pr-mismatch")
        with self.assertRaises(Stop) as caught:
            guards.validate_pr_identity(
                {"number": 1, "state": "open",
                 "body": f"Mirror of {MR_URL}\n"},
                MR_URL, {"entities": [{"github_pr_number": 1,
                                       "gitlab_mr_iid": MR_IID + 1}]},
                mr_iid=MR_IID)
        self.assertEqual(caught.exception.reason,
                         "discussion-map-mr-mismatch")



if __name__ == "__main__":
    raise SystemExit(unittest.main())
