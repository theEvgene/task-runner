"""Offline end-to-end regressions for mirror-mr review items 6, 7, 9, 14."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import Workspace, git  # noqa: E402
from test_mirror_mr_refresh import (github_comments, map_file, read_json,  # noqa: E402
                                    refresh_cli, refresh_round, set_mr,
                                    write_json)
import dell_mirror_refresh  # noqa: E402
import mirror_mr_discussions as discussions  # noqa: E402

if __package__:
    from .test_mirror_mr_discussions import active_entity  # noqa: E402
else:
    from test_mirror_mr_discussions import active_entity  # noqa: E402


class MissingAnchorRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_missing_file_and_out_of_range_line_first_import_as_issue_copies(self) -> None:
        set_mr(
            self.ws, file_lines={"work.txt": ["base", "feature"]},
            discussions=[
                {"id": "missing", "notes": [{
                    "id": 801, "body": "missing file note",
                    "position": {"new_path": "missing.txt", "new_line": 2}}]},
                {"id": "range", "notes": [{
                    "id": 802, "body": "out of range note",
                    "position": {"new_path": "work.txt", "new_line": 99}}]},
            ])
        proc, receipt, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        comments = github_comments(self.ws)
        self.assertEqual(len(comments), 2)
        for needle, location in (("missing file note", "missing.txt:2"),
                                 ("out of range note", "work.txt:99")):
            with self.subTest(location=location):
                comment = next(c for c in comments.values()
                               if needle in c["body"])
                self.assertIsNone(comment["path"])
                self.assertIsNone(comment["line"])
                self.assertFalse(comment["is_review"])
                self.assertTrue(comment["outdated"])
                self.assertIn("Outdated mirror copy", comment["body"])
                self.assertIn(location, comment["body"])
        by_note = {e["gitlab_note_id"]: e
                   for e in read_json(map_file(self.ws))["entities"]}
        for note_id in (801, 802):
            anchor = by_note[note_id]["anchor"]
            self.assertIsNone(anchor["post_path"])
            self.assertIsNone(anchor["line_hash"])
            self.assertTrue(by_note[note_id]["outdated"])
        self.assertEqual(receipt["summary"]["outdatedCopies"], 2)


class MixedResolutionRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_mixed_resolution_recreates_viable_root_before_reply(self) -> None:
        set_mr(
            self.ws, file_lines={"work.txt": ["base", "feature"]},
            discussions=[{"id": "d1", "notes": [
                {"id": 2101, "body": "resolved root", "resolvable": True,
                 "resolved": True, "position": {
                     "new_path": "work.txt", "new_line": 2}},
                {"id": 2102, "body": "open reply", "resolvable": True,
                 "resolved": False},
            ]}])
        proc1, _, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        self.assertEqual(len(github_comments(self.ws)), 2)
        for entity in read_json(map_file(self.ws))["entities"]:
            self.assertEqual(entity["state"], "active")

        gstate = read_json(self.ws.gitlab_state)
        gstate["mrs"]["7"]["discussions"][0]["resolved"] = True
        write_json(self.ws.gitlab_state, gstate)
        proc2, _, _, _, _, _ = refresh_round(
            self.ws, state_name="closed-state.json",
            receipt_name="closed-receipt.json")
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(len(github_comments(self.ws)), 0)
        for entity in read_json(map_file(self.ws))["entities"]:
            self.assertEqual(entity["state"], "deleted")

        gstate = read_json(self.ws.gitlab_state)
        discussion = gstate["mrs"]["7"]["discussions"][0]
        discussion["resolved"] = False
        discussion["notes"][0]["resolved"] = True
        discussion["notes"][1]["resolved"] = False
        write_json(self.ws.gitlab_state, gstate)
        proc3, receipt3, _, _, _, _ = refresh_round(
            self.ws, state_name="reopen-state.json",
            receipt_name="reopen-receipt.json")
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertEqual(receipt3["summary"]["actions"]["restore"], 2)
        comments = github_comments(self.ws)
        self.assertEqual(len(comments), 2)
        bodies = " ".join(str(c["body"]) for c in comments.values())
        self.assertIn("resolved root", bodies)
        self.assertIn("open reply", bodies)
        for entity in read_json(map_file(self.ws))["entities"]:
            self.assertEqual(entity["state"], "active")


class RefreshFailureRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_final_listing_failure_is_unknown_and_retries_one_post(self) -> None:
        set_mr(self.ws, discussions=[{
            "id": "d1", "notes": [{"id": 901, "body": "root body"}]}])
        self.ws.extra_env["MIRROR_FIXTURE_FAIL_LIST_COMMENTS"] = "1"
        proc, receipt, state, _, state_path, receipt_path = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual((receipt["verdict"], receipt["reason"]),
                         ("unknown", "discussion-read-failed"))
        self.assertTrue(state["jobId"])
        self.assertEqual(len(github_comments(self.ws)), 1)

        self.ws.extra_env.pop("MIRROR_FIXTURE_FAIL_LIST_COMMENTS")
        proc2, receipt2, state2 = refresh_cli(
            self.ws, state_path, receipt_path)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["verdict"], "refreshed")
        self.assertIsNone(state2["jobId"])
        self.assertEqual(len(github_comments(self.ws)), 1)

    def test_second_visibility_failure_after_push_is_structured(self) -> None:
        self.ws.extra_env["MIRROR_FIXTURE_FAIL_VISIBILITY_AT"] = "2"
        proc, receipt, state, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual((receipt["verdict"], receipt["reason"]),
                         ("mismatch", "destination-unverified"))
        self.assertIn("simulated visibility read failure", receipt["detail"])
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        self.assertIsNone(state["jobId"])
        gh = read_json(self.ws.github_state)
        self.assertEqual(gh["prs"], {})
        heads = git("ls-remote", "--heads", str(self.ws.github_origin))
        self.assertIn(self.ws.feature, heads)
        self.assertIn(self.ws.base, heads)


class DellRefreshOsErrorTests(unittest.TestCase):
    def test_oserror_receipt_is_unknown_and_exit_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mirror = root / "mirror"
            mirror.mkdir()
            receipt = root / "receipt.json"
            argv = [
                "--queue", str(root / "queue"),
                "--key-file", str(root / "key"),
                "--job-id", "a" * 32,
                "--shared", str(root / "shared"),
                "--mirror-dir", str(mirror),
                "--mapping-file", str(root / "mapping.json"),
                "--mr-url", "https://gitlab.fixture.invalid/group/project/"
                            "-/merge_requests/7",
                "--state", str(root / "state.json"),
                "--receipt", str(receipt),
            ]
            out, err = io.StringIO(), io.StringIO()
            with patch.object(dell_mirror_refresh, "load_mapping",
                              side_effect=OSError("simulated disk failure")):
                with redirect_stdout(out), redirect_stderr(err):
                    code = dell_mirror_refresh.main(argv)
            self.assertEqual(code, 3)
            data = read_json(receipt)
            self.assertEqual((data["verdict"], data["reason"]),
                             ("unknown", "io-error"))
            self.assertIn("simulated disk failure", data["detail"])


class MalformedMapRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_malformed_and_wrong_iid_maps_stop_before_github_writes(self) -> None:
        gh_before = self.ws.github_state.read_bytes()
        map_path = self.ws.root / "bad-map.json"
        malformed = active_entity(10, "body")
        malformed.pop("gitlab_note_id")
        write_json(map_path, {"version": discussions.MAP_SCHEMA,
                              "entities": [malformed]})
        map_before = map_path.read_bytes()
        proc, receipt, _, _, _, _ = refresh_round(self.ws, map_path=map_path)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual((receipt["verdict"], receipt["reason"]),
                         ("mismatch", "discussion-map-malformed"))
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)
        self.assertEqual(self.ws.github_state.read_bytes(), gh_before)
        self.assertEqual(git("ls-remote", "--heads",
                             str(self.ws.github_origin)), "")
        self.assertEqual(map_path.read_bytes(), map_before)

        wrong = active_entity(11, "other", disc_id="d2")
        wrong["gitlab_mr_iid"] = 8
        write_json(map_path, {"version": discussions.MAP_SCHEMA,
                              "entities": [wrong]})
        map_wrong_before = map_path.read_bytes()
        proc2, receipt2, _, _, _, _ = refresh_round(
            self.ws, state_name="iid-state.json",
            receipt_name="iid-receipt.json", map_path=map_path)
        self.assertEqual(proc2.returncode, 1, proc2.stderr)
        self.assertEqual((receipt2["verdict"], receipt2["reason"]),
                         ("mismatch", "discussion-map-mr-mismatch"))
        self.assertNotIn("Traceback", proc2.stdout + proc2.stderr)
        self.assertEqual(self.ws.github_state.read_bytes(), gh_before)
        self.assertEqual(git("ls-remote", "--heads",
                             str(self.ws.github_origin)), "")
        self.assertEqual(map_path.read_bytes(), map_wrong_before)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
