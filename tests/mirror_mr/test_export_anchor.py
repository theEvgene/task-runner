"""Anchored discussion lines are verified against pinned git objects.

These tests intentionally omit the legacy ``file_lines`` fixture field: the
Lenovo export must read anchored lines from the exact exported source commit,
so changed or missing lines become stale/outdated on the next refresh.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import (FEATURE_BRANCH, MR_IID, Workspace,
                            fixture_worker_cwd, git, run)  # noqa: E402
import mirror_mr_discussions as discussions  # noqa: E402

ANCHORED_BODY = "line note"


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def refresh_round(ws: Workspace):
    state_path = ws.root / "anchor-state.json"
    receipt_path = ws.root / "anchor-receipt.json"
    map_path = ws.root / "discussions-map.json"
    cmd = [sys.executable, str(SCRIPTS / "mirror_mr.py"), "refresh",
           "--mr", str(MR_IID),
           "--mapping-file", str(ws.mapping), "--shared", str(ws.shared),
           "--mirror-dir", str(ws.mirror), "--queue", str(ws.queue),
           "--key-file", str(ws.key),
           "--lenovo-checkout", fixture_worker_cwd(ws.lenovo),
           "--python", ws.python, "--lenovo-driver-dir", str(SCRIPTS),
           "--state", str(state_path), "--receipt", str(receipt_path),
           "--discussion-map", str(map_path),
           "--fetch-timeout", "0.4", "--poll", "0.05",
           "--github-dir", str(TESTS_DIR), "--discussions", "open"]
    proc = run(cmd, env=ws.env())
    if proc.returncode == 3 and state_path.is_file():
        state = read_json(state_path)
        if state.get("jobId"):
            _, job_proc = ws.run_job(state["jobId"])
            if job_proc.returncode == 0:
                proc = run(cmd, env=ws.env())
    return proc, read_json(receipt_path), map_path


def set_anchor_discussion(ws: Workspace, *, path: str = "work.txt",
                          line: int = 2, body: str = ANCHORED_BODY) -> None:
    state = read_json(ws.gitlab_state)
    record = state["mrs"][str(MR_IID)]
    record.pop("file_lines", None)
    record.pop("fileLines", None)
    record["discussions"] = [{"id": "d1", "notes": [{
        "id": 201, "body": body,
        "position": {"new_path": path, "new_line": line}}]}]
    write_json(ws.gitlab_state, state)


def commit_feature_file(ws: Workspace, text: str | None) -> str:
    target = ws.lenovo / "work.txt"
    if text is None:
        git("rm", "-q", "work.txt", cwd=ws.lenovo)
    else:
        target.write_text(text, encoding="utf-8")
        git("add", "work.txt", cwd=ws.lenovo)
    git("commit", "-qm", "change anchored file", cwd=ws.lenovo)
    git("push", "-q", "origin", FEATURE_BRANCH, cwd=ws.lenovo)
    revision = git("rev-parse", "--verify", FEATURE_BRANCH, cwd=ws.lenovo)
    state = read_json(ws.gitlab_state)
    record = state["mrs"][str(MR_IID)]
    record["source_sha"] = revision
    record.pop("file_lines", None)
    record.pop("fileLines", None)
    write_json(ws.gitlab_state, state)
    return revision


class ExportAnchorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)

    def _anchored_entity(self, map_path: Path) -> dict:
        mapping = read_json(map_path)
        return next(entity for entity in mapping["entities"]
                    if entity["gitlab_note_id"] == 201)

    def _comment_body(self, ws: Workspace) -> str:
        github = read_json(ws.github_state)
        comment = next(iter(next(iter(github["prs"].values()))
                            ["comments"].values()))
        return comment["body"]

    def test_changed_actual_file_line_marks_copy_outdated_without_file_lines(self) -> None:
        set_anchor_discussion(self.ws)
        proc, receipt, map_path = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["summary"]["outdatedCopies"], 0)
        entity = self._anchored_entity(map_path)
        self.assertEqual(entity["anchor"]["line_hash"],
                         discussions.content_hash("feature"))
        self.assertFalse(entity["outdated"])
        self.assertNotIn("Outdated mirror copy",
                         self._comment_body(self.ws))

        self.assertNotEqual(commit_feature_file(
            self.ws, "base\nfeature changed\n"), self.ws.feature)
        proc2, receipt2, map_path = refresh_round(self.ws)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["summary"]["outdatedCopies"], 1)
        entity2 = self._anchored_entity(map_path)
        self.assertTrue(entity2["outdated"])
        self.assertEqual(entity2["anchor"]["line_hash"],
                         discussions.content_hash("feature"))
        body = self._comment_body(self.ws)
        self.assertIn("Outdated mirror copy", body)
        self.assertIn("work.txt:2", body)

    def test_missing_actual_file_line_marks_copy_outdated_without_file_lines(self) -> None:
        set_anchor_discussion(self.ws)
        proc, receipt, map_path = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["summary"]["outdatedCopies"], 0)
        self.assertFalse(self._anchored_entity(map_path)["outdated"])

        commit_feature_file(self.ws, "base\n")
        proc2, receipt2, map_path = refresh_round(self.ws)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["summary"]["outdatedCopies"], 1)
        self.assertTrue(self._anchored_entity(map_path)["outdated"])
        self.assertIn("Outdated mirror copy",
                      self._comment_body(self.ws))

    def test_removed_actual_file_marks_copy_outdated_without_file_lines(self) -> None:
        set_anchor_discussion(self.ws)
        proc, receipt, map_path = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["summary"]["outdatedCopies"], 0)

        commit_feature_file(self.ws, None)
        proc2, receipt2, map_path = refresh_round(self.ws)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["summary"]["outdatedCopies"], 1)
        self.assertTrue(self._anchored_entity(map_path)["outdated"])
        self.assertIn("Outdated mirror copy",
                      self._comment_body(self.ws))


if __name__ == "__main__":
    raise SystemExit(unittest.main())
