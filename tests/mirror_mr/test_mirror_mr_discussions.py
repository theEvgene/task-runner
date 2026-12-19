"""Pure discussion mapping, diff-planner, and UTF-8 regression tests."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

import mirror_mr_discussions as discussions  # noqa: E402
import mirror_mr_sync as sync  # noqa: E402
import mirror_mr_utf8 as utf8  # noqa: E402
from mirror_mr_summary import build_summary  # noqa: E402

SHA = "a" * 40


def raw_disc(disc_id: str, notes: list, *, resolved: bool = False) -> dict:
    return {"id": disc_id, "resolved": resolved, "notes": notes}


def raw_note(note_id: int, body: str, *, path: str | None = None,
             line: int | None = None, system: bool = False,
             outdated: bool = False) -> dict:
    note = {"id": note_id, "body": body, "system": system,
            "outdated": outdated}
    if path and line:
        note["position"] = {"new_path": path, "new_line": line}
    return note


def active_entity(note_id: int, body: str, *, comment_id: int = 2000,
                  thread_id: str = "gh-thread-2000",
                  anchor: dict | None = None, state: str = "active",
                  outdated: bool = False, is_root: bool = True,
                  disc_id: str = "d1") -> dict:
    return {
        "gitlab_mr_iid": 7, "gitlab_discussion_id": disc_id,
        "gitlab_note_id": note_id, "github_pr_number": 1,
        "github_thread_id": thread_id, "github_comment_id": comment_id,
        "content_hash": discussions.content_hash(body),
        "source_revision": SHA, "last_synced_at": "2026-01-01T00:00:00+00:00",
        "state": state, "is_root": is_root, "anchor": anchor,
        "outdated": outdated, "rendered_hash": None,
    }


class MappingShapeTests(unittest.TestCase):
    def test_required_entity_fields_and_utf8_roundtrip(self) -> None:
        body = "Привет, **мир**\n\n> «цитата»\n- строка"
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=[raw_disc("d1", [raw_note(11, body)])])
        entity = plan["work"][next(iter(plan["work"]))]
        for field in discussions.REQUIRED_ENTITY_FIELDS:
            self.assertIn(field, entity)
        self.assertEqual(entity["content_hash"],
                         hashlib.sha256(body.encode("utf-8")).hexdigest())
        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp) / "_tmp-map-utf8.json"
            stored = dict(entity)
            stored["preview"] = body
            discussions.save_map(saved, {"version": discussions.MAP_SCHEMA,
                                         "entities": [stored]})
            raw = saved.read_bytes()
            self.assertIn("Привет".encode("utf-8"), raw)
            self.assertNotIn(b"\\u041f", raw)
            self.assertNotIn(utf8.REPLACEMENT.encode("utf-8"), raw)
            loaded = discussions.load_map(saved)
            self.assertEqual(loaded["entities"][0]["content_hash"],
                             entity["content_hash"])
            self.assertEqual(loaded["entities"][0]["preview"], body)

    def test_system_notes_are_skipped_and_first_user_note_is_root(self) -> None:
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=[raw_disc("d1", [
                raw_note(1, "system", system=True),
                raw_note(2, "root body"),
                raw_note(3, "reply body"),
            ])])
        by_note = {key[2]: action for key, action in
                   ((a["key"], a) for a in plan["actions"])}
        self.assertEqual(by_note[2]["op"], "create")
        self.assertTrue(by_note[2]["entity"]["is_root"])
        self.assertEqual(by_note[3]["op"], "add_reply")
        self.assertFalse(by_note[3]["entity"]["is_root"])
        self.assertEqual(by_note[3]["parent_key"][2], 2)
        self.assertNotIn(1, {key[2] for key in plan["work"]})


class DiffStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.empty = {"version": discussions.MAP_SCHEMA, "entities": []}

    def plan(self, entities, raw, mode="open-only", file_lines=None):
        return discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": entities},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=raw, file_lines=file_lines, mode=mode)

    def test_new_discussion_create_and_new_reply_add_to_thread(self) -> None:
        plan = self.plan([], [raw_disc("d1", [
            raw_note(10, "root"), raw_note(11, "reply")])])
        ops = [action["op"] for action in plan["actions"]]
        self.assertEqual(ops, ["create", "add_reply"])
        self.assertIsNone(plan["actions"][0]["parent_key"])
        self.assertEqual(plan["actions"][1]["parent_key"], (7, "d1", 10))
        self.assertEqual(plan["open_discussions"], 1)
        self.assertEqual(plan["open_notes"], 2)

    def test_edited_text_updates_existing_copy(self) -> None:
        entity = active_entity(10, "old body")
        plan = self.plan([entity], [raw_disc("d1", [raw_note(10, "new body")])])
        action = plan["actions"][0]
        self.assertEqual(action["op"], "update")
        self.assertEqual(action["reason"], "edited")
        self.assertEqual(action["body"], "new body")

    def test_resolved_closed_delete_open_only_and_hide_review(self) -> None:
        closed = [raw_disc("d1", [raw_note(10, "body")], resolved=True)]
        open_plan = self.plan([active_entity(10, "body")], closed, "open-only")
        self.assertEqual(open_plan["actions"][0]["op"], "delete")
        self.assertEqual(open_plan["actions"][0]["target_state"], "deleted")
        review_plan = self.plan([active_entity(10, "body")], closed, "review")
        self.assertEqual(review_plan["actions"][0]["op"], "hide")
        self.assertEqual(review_plan["actions"][0]["target_state"], "hidden")

    def test_reopened_restores_hidden_without_recreate_deleted_with_recreate(self) -> None:
        reopened = [raw_disc("d1", [raw_note(10, "body")])]
        hidden = active_entity(10, "body", state="hidden")
        action = self.plan([hidden], reopened)["actions"][0]
        self.assertEqual(action["op"], "restore")
        self.assertFalse(action["recreate"])
        deleted = active_entity(10, "body", state="deleted")
        action2 = self.plan([deleted], reopened)["actions"][0]
        self.assertEqual(action2["op"], "restore")
        self.assertTrue(action2["recreate"])

    def test_unchanged_is_noop(self) -> None:
        entity = active_entity(10, "same body")
        plan = self.plan([entity], [raw_disc("d1", [raw_note(10, "same body")])])
        action = plan["actions"][0]
        self.assertEqual(action["op"], "noop")
        self.assertEqual(action["reason"], "unchanged")
        self.assertEqual(plan["counts"]["noop"], 1)
        self.assertFalse(any(plan["counts"][name] for name in
                             ("create", "add_reply", "update", "delete",
                              "hide", "restore")))

    def test_all_six_states_in_one_mixed_plan(self) -> None:
        entities = [
            active_entity(10, "same", disc_id="same"),
            active_entity(20, "old", disc_id="edit", comment_id=2001),
            active_entity(30, "closed", disc_id="closed", comment_id=2002),
            active_entity(40, "reopen", disc_id="reopen", comment_id=2003,
                          state="deleted", outdated=False),
        ]
        raw = [
            raw_disc("same", [raw_note(10, "same")]),
            raw_disc("edit", [raw_note(20, "new")]),
            raw_disc("closed", [raw_note(30, "closed")], resolved=True),
            raw_disc("reopen", [raw_note(40, "reopen")]),
            raw_disc("new", [raw_note(50, "root"), raw_note(51, "reply")]),
        ]
        plan = self.plan(entities, raw)
        ops = [action["op"] for action in plan["actions"]]
        self.assertEqual(ops.count("noop"), 1)
        for expected in ("create", "add_reply", "update", "delete", "restore"):
            self.assertIn(expected, ops)


class OutdatedAnchorTests(unittest.TestCase):
    def test_outdated_preserves_original_anchor_and_marks_copy(self) -> None:
        files = {"src/a.py": ["one", "two", "three"]}
        plan0 = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=[raw_disc("d1", [raw_note(
                10, "comment", path="src/a.py", line=2)])],
            file_lines=files)
        entity = next(iter(plan0["work"].values()))
        self.assertEqual(entity["anchor"]["path"], "src/a.py")
        self.assertEqual(entity["anchor"]["line"], 2)
        self.assertEqual(entity["anchor"]["original_line"], 2)
        self.assertEqual(entity["anchor"]["commit_sha"], SHA)
        self.assertEqual(entity["anchor"]["line_hash"],
                         discussions.content_hash("two"))
        self.assertFalse(entity["outdated"])
        entity.update({"state": "active", "github_comment_id": 900,
                       "github_thread_id": "gh-thread-900"})
        changed_files = {"src/a.py": ["one", "two shifted", "three"]}
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": [entity]},
            mr_iid=7, pr_number=1, source_revision="b" * 40,
            discussions=[raw_disc("d1", [raw_note(
                10, "comment", path="src/a.py", line=2)])],
            file_lines=changed_files)
        action = plan["actions"][0]
        self.assertEqual(action["op"], "update")
        self.assertTrue(action["outdated"])
        anchor = action["anchor"]
        self.assertEqual((anchor["path"], anchor["line"]), ("src/a.py", 2))
        self.assertEqual(anchor["line_hash"],
                         discussions.content_hash("two"))
        updated = plan["work"][action["key"]]
        self.assertEqual((updated["anchor"]["path"], updated["anchor"]["line"]),
                         ("src/a.py", 2))
        rendered = sync.render_body(action["body"], True, anchor)
        self.assertIn("Outdated mirror copy", rendered)
        self.assertIn("src/a.py:2", rendered)
        self.assertEqual(sync.render_body(action["body"], False, anchor),
                         action["body"])

    def test_missing_anchor_line_becomes_outdated_without_neighbor_rebind(self) -> None:
        files = {"src/a.py": ["one", "two"]}
        plan0 = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=[raw_disc("d1", [raw_note(
                10, "comment", path="src/a.py", line=2)])],
            file_lines=files)
        entity = next(iter(plan0["work"].values()))
        entity.update({"state": "active", "github_comment_id": 900,
                       "github_thread_id": "gh-thread-900"})
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": [entity]},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=[raw_disc("d1", [raw_note(
                10, "comment", path="src/a.py", line=2)])],
            file_lines={"src/a.py": ["one"]})
        action = plan["actions"][0]
        self.assertTrue(action["outdated"])
        self.assertEqual(action["anchor"]["line"], 2)

    def test_first_import_old_position_head_sha_stays_outdated_without_inline(self) -> None:
        old_sha, new_sha = "a" * 40, "b" * 40
        raw = [raw_disc("d1", [{
            "id": 10, "body": "old position comment",
            "position": {"head_sha": old_sha, "new_path": "x",
                         "new_line": 1},
        }])]
        normalised = discussions.normalise_gitlab_discussions(raw)
        self.assertEqual(normalised[0]["notes"][0]["anchor"]["head_sha"],
                         old_sha)
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=new_sha,
            discussions=raw, file_lines={"x": ["replacement"]})
        action = plan["actions"][0]
        self.assertEqual(action["op"], "create")
        self.assertTrue(action["outdated"])
        anchor = action["anchor"]
        self.assertEqual((anchor["path"], anchor["line"]), ("x", 1))
        self.assertEqual(anchor["head_sha"], old_sha)
        self.assertEqual(anchor["commit_sha"], old_sha)
        self.assertIsNone(anchor["line_hash"])
        self.assertIsNone(anchor["post_path"])
        published = {}

        class RecordingGitHub:
            def create_discussion_comment(self, repo, pr_number, body, *,
                                          path=None, line=None,
                                          commit_id=None, outdated=False,
                                          **kwargs):
                published.update(path=path, line=line, commit_id=commit_id,
                                 outdated=outdated, body=body,
                                 kwargs=kwargs)
                return {"id": 91, "comment_id": 91,
                        "thread_id": "issue-thread-91"}

            def list_pr_comments(self, repo, pr_number):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            map_path = Path(tmp) / "map.json"
            sync.sync_discussions(
                RecordingGitHub(), "o/r", 1, {}, map_path, plan,
                source_revision=new_sha)
            saved = discussions.load_map(map_path)["entities"][0]
        self.assertIsNone(published["path"])
        self.assertIsNone(published["line"])
        self.assertNotIn("side", published["kwargs"])
        self.assertEqual(published["commit_id"], old_sha)
        self.assertTrue(published["outdated"])
        self.assertIn("Outdated mirror copy", published["body"])
        self.assertIn("x:1", published["body"])
        self.assertEqual(saved["anchor"]["commit_sha"], old_sha)
        self.assertEqual(saved["anchor"]["head_sha"], old_sha)
        self.assertTrue(saved["outdated"])


class DeletedLineSideTests(unittest.TestCase):
    def _raw_deleted(self, *, old_path: str | None = "src/a.py",
                     new_path: str | None = "src/a.py"):
        position = {"old_line": 3, "new_line": None}
        if old_path is not None:
            position["old_path"] = old_path
        if new_path is not None:
            position["new_path"] = new_path
        return [raw_disc("d1", [{"id": 10, "body": "deleted line note",
                                 "position": position}])]

    def test_deleted_line_preserves_old_path_left_anchor(self) -> None:
        normalised = discussions.normalise_gitlab_discussions(
            self._raw_deleted(old_path="old/a.py", new_path="new/a.py"))
        note = normalised[0]["notes"][0]
        self.assertTrue(note["outdated"])
        self.assertEqual(note["anchor"],
                         {"path": "old/a.py", "line": 3, "side": "LEFT",
                          "post_path": "old/a.py"})
        self.assertEqual(note["anchor"]["side"], "LEFT")

    def test_deleted_replacement_line_posts_left_not_right(self) -> None:
        files = {"src/a.py": ["one", "two", "replacement"]}
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=self._raw_deleted(), file_lines=files)
        action = plan["actions"][0]
        self.assertEqual(action["op"], "create")
        self.assertTrue(action["outdated"])
        self.assertEqual(action["anchor"]["side"], "LEFT")
        self.assertEqual(action["anchor"]["post_path"], "src/a.py")
        record = {}

        class RecordingGitHub:
            def create_discussion_comment(self, repo, pr_number, body, *,
                                          path=None, line=None,
                                          commit_id=None, outdated=False,
                                          side="RIGHT"):
                record.update(path=path, line=line, commit_id=commit_id,
                              outdated=outdated, side=side, body=body)
                return {"id": 55, "comment_id": 55,
                        "thread_id": "gh-thread-55", "path": path,
                        "line": line, "side": side}

            def list_pr_comments(self, repo, pr_number):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            sync.sync_discussions(
                RecordingGitHub(), "o/r", 1, {}, Path(tmp) / "map.json",
                plan, source_revision=SHA)
        self.assertEqual((record["path"], record["line"], record["side"]),
                         ("src/a.py", 3, "LEFT"))
        self.assertTrue(record["outdated"])
        self.assertIn("Outdated mirror copy", record["body"])
        self.assertIn("src/a.py:3", record["body"])

    def test_unrepresentable_deleted_line_is_unanchored_outdated(self) -> None:
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=SHA,
            discussions=self._raw_deleted(old_path=None,
                                          new_path="src/a.py"),
            file_lines={"src/a.py": ["one", "two", "replacement"]})
        anchor = plan["actions"][0]["anchor"]
        self.assertEqual(anchor["side"], "LEFT")
        self.assertIsNone(anchor["post_path"])
        record = {}

        class RecordingGitHub:
            def create_discussion_comment(self, repo, pr_number, body, *,
                                          path=None, line=None,
                                          commit_id=None, outdated=False,
                                          **kwargs):
                record.update(path=path, line=line, outdated=outdated,
                              body=body, kwargs=kwargs)
                return {"id": 77, "comment_id": 77,
                        "thread_id": "issue-thread-77"}

            def list_pr_comments(self, repo, pr_number):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            sync.sync_discussions(
                RecordingGitHub(), "o/r", 1, {}, Path(tmp) / "map.json",
                plan, source_revision=SHA)
        self.assertIsNone(record["path"])
        self.assertIsNone(record["line"])
        self.assertNotIn("side", record["kwargs"])
        self.assertTrue(record["outdated"])
        self.assertIn("Outdated mirror copy", record["body"])
        self.assertIn("src/a.py:3", record["body"])

    def test_production_github_ops_posts_left_side(self) -> None:
        import github_ops
        seen = {}

        def fake_gh(*args, **kwargs):
            seen["args"] = args
            seen["payload"] = json.loads(kwargs["input_text"])
            return json.dumps({"id": 9, "body": "x", "path": "src/a.py",
                               "line": 3, "side": "LEFT"})

        with patch.object(github_ops, "_gh", fake_gh):
            github_ops.create_discussion_comment(
                "o/r", 1, "body", path="src/a.py", line=3,
                commit_id=SHA, outdated=True, side="LEFT")
        args, payload = seen["args"], seen["payload"]
        self.assertIn("--input", args)
        self.assertEqual(args[args.index("--input") + 1], "-")
        self.assertEqual(
            (payload["side"], payload["line"], payload["path"],
             payload["commit_id"], payload["body"]),
            ("LEFT", 3, "src/a.py", SHA, "body"))


class SummaryAndUtf8Tests(unittest.TestCase):
    def test_summary_has_required_russian_rows_and_structured_fields(self) -> None:
        summary = build_summary(
            mr_iid=7, mr_url="https://x/y/-/merge_requests/7", pr_number=3,
            pr_url="https://github/x/y/pull/3",
            base={"branch": "main", "sha": SHA, "updated": False},
            head={"branch": "feature", "sha": "b" * 40, "updated": True},
            title="Заголовок", description="Описание\nстрока", draft=True,
            open_discussions=2, open_notes=3, outdated_copies=1,
            local_preserved=4, discussions_mode="open-only",
            counts={"create": 1}, changed=True)
        table = summary["table"]
        for label in ("MR !7 -> PR #3", "База", "Ветка", "Заголовок",
                      "Описание", "Открытые обсуждения", "Сообщения в них",
                      "Устаревшие копии", "Повторное ревью"):
            self.assertIn(label, table)
        self.assertEqual(summary["openDiscussions"], 2)
        self.assertEqual(summary["openNotes"], 3)
        self.assertEqual(summary["outdatedCopies"], 1)
        self.assertTrue(summary["needsReReview"])
        self.assertTrue(summary["draft"])

    def test_guard_text_rejects_replacement_character(self) -> None:
        with self.assertRaises(ValueError):
            utf8.guard_text({"title": "ok \ufffd broken"})
        utf8.guard_text({"title": "Привет", "body": "«цитата»\nновая"})
        self.assertTrue(utf8.contains_replacement(["a", {"b": "\ufffd"}]))
        self.assertIn("Привет", utf8.json_text({"title": "Привет"}))


if __name__ == "__main__":
    raise SystemExit(unittest.main())
