"""Focused regressions for mirror-mr review items 4-7, 9, and 14."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

if __package__:
    from .test_mirror_mr_discussion_recovery import LostResponseGitHub
    from .test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                             raw_disc, raw_note, sync)
else:
    from test_mirror_mr_discussion_recovery import LostResponseGitHub
    from test_mirror_mr_discussions import (SHA, active_entity, discussions,
                                            raw_disc, raw_note, sync)

SPEC = importlib.util.spec_from_file_location(
    "production_review_batch_github_ops", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)


def plan(entities, raw, *, mr_iid=7, pr_number=1, file_lines=None,
         mode="open-only"):
    return discussions.plan_discussion_sync(
        {"version": discussions.MAP_SCHEMA, "entities": entities},
        mr_iid=mr_iid, pr_number=pr_number, source_revision=SHA,
        discussions=raw, file_lines=file_lines, mode=mode)


def sync_plan(github, map_path, entities, raw):
    return sync.sync_discussions(
        github, "o/r", 1, {}, map_path, plan(entities, raw),
        source_revision=SHA)


class PersistThenFailGitHub:
    """Persist one root comment, then lose its response."""

    def __init__(self) -> None:
        self.comments = []
        self.create_calls = self.update_calls = 0

    def create_discussion_comment(self, repo, pr_number, body, *, path=None,
                                  line=None, commit_id=None, outdated=False,
                                  side="RIGHT"):
        self.create_calls += 1
        review = bool(path and line)
        row = {
            "id": 1001, "comment_id": 1001,
            "thread_id": "gh-thread-1001" if review else "issue-thread-1001",
            "body": body, "path": path, "line": line,
            "side": side if review else None, "commit_id": commit_id,
            "outdated": bool(outdated), "is_review": review,
            "in_reply_to_id": None,
        }
        self.comments.append(row)
        raise RuntimeError("simulated lost POST response after write")

    def update_discussion_comment(self, *args, **kwargs):
        self.update_calls += 1
        raise AssertionError("unexpected update")

    def list_pr_comments(self, repo, pr_number):
        return [dict(row) for row in self.comments]


class OriginalCoordinatesAndConflictTests(unittest.TestCase):
    def test_production_comment_record_preserves_original_coordinates(self) -> None:
        row = {
            "id": 77, "body": "same body", "path": "src/a.py", "line": 6,
            "side": "RIGHT", "commit_id": "b" * 40,
            "original_line": 5, "original_position": 42,
            "original_commit_id": SHA, "user": {"login": "reviewer"},
        }
        record = github_ops._comment_record(row)
        self.assertEqual(record["line"], 6)
        self.assertEqual(record["original_line"], 5)
        self.assertEqual(record["original_position"], 42)
        self.assertEqual(record["commit_id"], "b" * 40)
        self.assertEqual(record["original_commit_id"], SHA)

    def test_moved_line_lost_post_matches_creation_identity_without_repost(self) -> None:
        raw = [raw_disc("d1", [raw_note(
            10, "root body", path="src/a.py", line=5)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_root=True)
            with self.assertRaises(discussions.Stop) as caught:
                sync_plan(github, map_path, [], raw)
            self.assertEqual((caught.exception.reason, caught.exception.code),
                             ("discussion-sync-partial", 3))
            saved = discussions.load_map(map_path)
            self.assertEqual((github.create_calls, len(github.comments)),
                             (1, 1))
            github.comments[0].update({
                "line": 6, "original_line": 5,
                "commit_id": "b" * 40, "original_commit_id": SHA,
            })
            sync_plan(github, map_path, saved["entities"], raw)
            self.assertEqual(
                (github.create_calls, github.update_calls,
                 len(github.comments)), (1, 0, 1))
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (final["state"], final["github_comment_id"]), ("active", 1001))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final)

    def test_same_marker_with_conflicting_body_stops_unknown_without_repost(self) -> None:
        raw = [raw_disc("d1", [raw_note(
            10, "root body", path="src/a.py", line=2)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path, lose_root=True)
            with self.assertRaises(discussions.Stop):
                sync_plan(github, map_path, [], raw)
            saved = discussions.load_map(map_path)
            pending = saved["entities"][0]
            mirror_id = pending["mirror_id"]
            github.comments[0]["body"] = (
                f"edited root body\n\n<!-- mirror-mr:{mirror_id} -->")
            with self.assertRaises(discussions.Stop) as caught:
                sync_plan(github, map_path, saved["entities"], raw)
            self.assertEqual(
                (caught.exception.reason, caught.exception.code,
                 caught.exception.verdict),
                ("discussion-recovery-marker-conflict", 3, "unknown"))
            self.assertEqual(
                (github.create_calls, github.update_calls,
                 len(github.comments)), (1, 0, 1))
            after = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (after["state"], after["github_comment_id"], after["mirror_id"],
                 after["post_intent"]),
                ("pending", None, mirror_id, pending["post_intent"]))


class MixedResolutionPlanningTests(unittest.TestCase):
    def _raw(self):
        return [{"id": "d1", "notes": [
            {"id": 21, "body": "resolved root", "resolvable": True,
             "resolved": True,
             "position": {"new_path": "src/a.py", "new_line": 2}},
            {"id": 22, "body": "open reply", "resolvable": True,
             "resolved": False},
        ]}]

    def test_initial_mixed_resolution_plans_viable_root_before_reply(self) -> None:
        result = plan([], self._raw())
        actions = [(a["op"], a["key"][2], a.get("parent_key"))
                   for a in result["actions"]]
        self.assertEqual(actions, [
            ("create", 21, None),
            ("add_reply", 22, (7, "d1", 21)),
        ])
        self.assertEqual(
            (result["open_discussions"], result["open_notes"]), (1, 1))
        self.assertEqual(result["counts"]["delete"], 0)

    def test_previously_mapped_mixed_resolution_keeps_root_and_reply(self) -> None:
        entities = [
            active_entity(21, "resolved root", comment_id=2001,
                          thread_id="gh-thread-2001",
                          anchor={"path": "src/a.py", "line": 2,
                                  "side": "RIGHT", "post_path": "src/a.py",
                                  "commit_sha": SHA}),
            active_entity(22, "open reply", comment_id=2002,
                          thread_id="gh-thread-2001", is_root=False),
        ]
        result = plan(entities, self._raw())
        self.assertEqual([a["op"] for a in result["actions"]],
                         ["noop", "noop"])

    def test_previously_deleted_root_and_reply_restore_in_parent_order(self) -> None:
        root = active_entity(
            21, "resolved root", comment_id=2001,
            thread_id="gh-thread-2001", state="deleted",
            anchor={"path": "src/a.py", "line": 2, "side": "RIGHT",
                    "post_path": "src/a.py", "commit_sha": SHA})
        reply = active_entity(
            22, "open reply", comment_id=2002,
            thread_id="gh-thread-2002", state="deleted", is_root=False)
        result = plan([root, reply], self._raw())
        actions = [(a["op"], a["key"][2], a["recreate"], a.get("parent_key"))
                   for a in result["actions"]]
        self.assertEqual(actions, [
            ("restore", 21, True, None),
            ("restore", 22, True, (7, "d1", 21)),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = LostResponseGitHub(map_path)
            sync_plan(github, map_path, [root, reply], self._raw())
            self.assertEqual(
                (github.create_calls, github.reply_calls,
                 github.update_calls, len(github.comments)), (1, 1, 0, 2))
            final = {e["gitlab_note_id"]: e
                     for e in discussions.load_map(map_path)["entities"]}
            self.assertEqual(
                (final[21]["state"], final[21]["github_comment_id"],
                 final[22]["state"], final[22]["github_comment_id"]),
                ("active", 1001, "active", 1002))


class CheckpointFailureTests(unittest.TestCase):
    def test_persistent_checkpoint_failure_keeps_intent_for_one_post_recovery(self) -> None:
        raw = [raw_disc("d1", [raw_note(
            10, "root body", path="src/a.py", line=2)])]
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            github = PersistThenFailGitHub()
            original_save = sync.save_map
            calls = []

            def fail_after_first(path, data):
                calls.append(1)
                if len(calls) >= 2:
                    raise OSError("simulated disk full")
                return original_save(path, data)

            with patch.object(sync, "save_map", fail_after_first):
                with self.assertRaises(discussions.Stop) as caught:
                    sync_plan(github, map_path, [], raw)
            self.assertEqual(
                (caught.exception.reason, caught.exception.code,
                 caught.exception.verdict),
                ("discussion-checkpoint-failed", 3, "unknown"))
            self.assertEqual(
                (github.create_calls, len(github.comments)), (1, 1))
            saved = discussions.load_map(map_path)
            pending = saved["entities"][0]
            self.assertEqual(pending["state"], "pending")
            self.assertIn(discussions.POST_INTENT_FIELD, pending)

            with patch.object(sync, "save_map", original_save):
                sync_plan(github, map_path, saved["entities"], raw)
            self.assertEqual(
                (github.create_calls, len(github.comments)), (1, 1))
            final = discussions.load_map(map_path)["entities"][0]
            self.assertEqual(
                (final["state"], final["github_comment_id"]), ("active", 1001))
            self.assertNotIn(discussions.POST_INTENT_FIELD, final)


class MapValidationTests(unittest.TestCase):
    def _write(self, path: Path, payload) -> None:
        path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8")

    def test_malformed_and_conflicting_maps_fail_before_actions(self) -> None:
        good = {"version": discussions.MAP_SCHEMA,
                "entities": [active_entity(10, "body")]}
        missing = json.loads(json.dumps(good))
        missing["entities"][0].pop("gitlab_note_id")
        wrong_type = json.loads(json.dumps(good))
        wrong_type["entities"][0]["github_pr_number"] = "1"
        duplicate = {"version": discussions.MAP_SCHEMA,
                     "entities": [active_entity(10, "body"),
                                  active_entity(10, "body")]}
        mixed = {"version": discussions.MAP_SCHEMA,
                 "entities": [active_entity(10, "body"),
                              dict(active_entity(11, "other",
                                                 disc_id="d2"),
                                   gitlab_mr_iid=8)]}
        bad_optional = json.loads(json.dumps(good))
        bad_optional["entities"][0]["anchor"] = "not-an-object"
        cases = (
            ("{", None, "discussion-map-malformed"),
            ({"version": discussions.MAP_SCHEMA}, None,
             "discussion-map-malformed"),
            (missing, None, "discussion-map-malformed"),
            (wrong_type, None, "discussion-map-malformed"),
            (duplicate, None, "discussion-map-malformed"),
            (bad_optional, None, "discussion-map-malformed"),
            (mixed, None, "discussion-map-mr-mismatch"),
            (good, 8, "discussion-map-mr-mismatch"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            for index, (payload, mr_iid, reason) in enumerate(cases):
                with self.subTest(index=index, reason=reason):
                    self._write(map_path, payload)
                    with self.assertRaises(discussions.Stop) as caught:
                        discussions.load_map(map_path, mr_iid=mr_iid)
                    self.assertEqual(caught.exception.reason, reason)

    def test_plan_rejects_missing_required_field_and_wrong_pr(self) -> None:
        broken = active_entity(10, "body")
        broken.pop("gitlab_note_id")
        with self.assertRaises(discussions.Stop) as caught:
            plan([broken], [], mode="review")
        self.assertEqual(caught.exception.reason, "discussion-map-malformed")

        foreign = active_entity(10, "body")
        foreign["github_pr_number"] = 2
        with self.assertRaises(discussions.Stop) as caught:
            plan([foreign], [])
        self.assertEqual(caught.exception.reason, "discussion-map-pr-mismatch")
        self.assertIn("PR #1", caught.exception.detail)
        self.assertIn("PR #2", caught.exception.detail)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
