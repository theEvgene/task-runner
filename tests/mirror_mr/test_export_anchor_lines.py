"""Sparse anchored line snapshots stay small and keep stale detection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

import lenovo_mr_export as export  # noqa: E402
import mirror_mr_discussions as discussions  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid"})
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          env=env, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def _discussions(*anchors: tuple[str, int, str]) -> list[dict]:
    notes = []
    for index, (path, line, body) in enumerate(anchors, start=1):
        anchor = {"path": path, "line": line, "side": "RIGHT",
                  "post_path": path}
        notes.append({"note_id": index, "body": body, "anchor": anchor,
                      "outdated": False, "closed": False,
                      "is_root": index == 1})
    return [{"discussion_id": "d1", "resolved": False, "notes": notes}]


class AnchorFileLinesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="anchor-lines-")
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "core.autocrlf", "false")

    def _commit(self, files: dict[str, str], message: str = "fixture") -> str:
        for name, text in files.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def test_one_batch_drains_missing_tree_and_invalid_utf8_before_next_blob(self):
        (self.repo / "invalid").write_bytes(b"valid\n" + b"x" * 70000 + b"\xff")
        path = "dir/- odd \u03bb.txt"
        revision = self._commit({path: "x" * 65535 + "\u03bb\r\n\nlast\r"})
        raw = _discussions(("missing\nsecond", 1, ""), ("dir", 1, ""),
                           ("invalid", 1, ""), (path, 3, ""), (path, 2, ""),
                           (path, 2, ""), (path, 4, ""))
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            result = export.anchored_file_lines(self.repo, revision, raw)
        self.assertEqual(result, {path: {"2": "", "3": "last"}})
        spawn.assert_called_once()
        self.assertIn("--batch", spawn.call_args.args[0])

    def test_large_file_returns_only_referenced_line_with_compact_json(self) -> None:
        lines = [f"line {number:05d} " + "x" * 80
                 for number in range(1, 20001)]
        revision = self._commit({"src/big.txt": "\n".join(lines) + "\n"})

        result = export.anchored_file_lines(
            self.repo, revision,
            _discussions(("src/big.txt", 12345, "large file note")))

        self.assertEqual(result,
                         {"src/big.txt": {"12345": lines[12344]}})
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(encoded.encode("utf-8")), 512)
        self.assertNotIn(lines[0], encoded)
        self.assertNotIn(lines[-1], encoded)

    def test_multiple_anchors_and_paths_use_pinned_commit(self) -> None:
        revision = self._commit({"src/a.txt": "one\ntwo\nthree\nfour\n",
                                 "src/b.txt": "alpha\nbeta\ngamma\n"})
        (self.repo / "src/a.txt").write_text("worktree edit\n",
                                             encoding="utf-8")
        first = _discussions(("src/a.txt", 3, "third"),
                             ("src/a.txt", 1, "first"),
                             ("src/b.txt", 2, "beta"))
        first.append({"discussion_id": "d2", "resolved": False, "notes": [{
            "note_id": 4, "body": "duplicate", "closed": False,
            "outdated": False, "is_root": True,
            "anchor": {"path": "src/a.txt", "line": 3, "side": "RIGHT"}}]})

        result = export.anchored_file_lines(self.repo, revision, first)

        self.assertEqual(result, {"src/a.txt": {"1": "one", "3": "three"},
                                  "src/b.txt": {"2": "beta"}})
        self.assertEqual(list(result["src/a.txt"]), ["1", "3"])

    def test_missing_files_lines_and_stale_detection_preserved(self) -> None:
        revision = self._commit({"work.txt": "base\nfeature\n",
                                 "empty.txt": ""})
        raw = _discussions(("work.txt", 2, "valid"),
                           ("work.txt", 99, "past end"),
                           ("missing.txt", 1, "missing file"),
                           ("empty.txt", 1, "empty file"))

        result = export.anchored_file_lines(self.repo, revision, raw)

        self.assertEqual(result,
                         {"work.txt": {"2": "feature"}, "empty.txt": {}})
        self.assertNotIn("missing.txt", result)
        self.assertNotIn("99", result["work.txt"])
        plan = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=revision,
            discussions=raw, file_lines=result)
        entities = {entity["gitlab_note_id"]: entity
                    for entity in plan["work"].values()}
        self.assertFalse(entities[1]["outdated"])
        self.assertEqual(entities[1]["anchor"]["line_hash"],
                         discussions.content_hash("feature"))
        for note_id in (2, 3, 4):
            self.assertTrue(entities[note_id]["outdated"])
            self.assertIsNone(entities[note_id]["anchor"]["line_hash"])

    def test_sparse_snapshot_detects_changed_line_and_keeps_list_compat(
            self) -> None:
        revision = self._commit({"work.txt": "base\nfeature\n"})
        raw = _discussions(("work.txt", 2, "note"))
        sparse = export.anchored_file_lines(self.repo, revision, raw)
        exported = json.loads(json.dumps(sparse, separators=(",", ":")))
        plan0 = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=revision,
            discussions=raw, file_lines=exported)
        entity = next(iter(plan0["work"].values()))
        self.assertFalse(entity["outdated"])
        self.assertEqual(entity["anchor"]["line_hash"],
                         discussions.content_hash("feature"))

        legacy = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": []},
            mr_iid=7, pr_number=1, source_revision=revision,
            discussions=raw, file_lines={"work.txt": ["base", "feature"]})
        legacy_entity = next(iter(legacy["work"].values()))
        self.assertFalse(legacy_entity["outdated"])
        self.assertEqual(legacy_entity["anchor"]["line_hash"],
                         discussions.content_hash("feature"))

        next_revision = self._commit({"work.txt": "base\nchanged\n"},
                                     message="change line")
        entity.update({"state": "active", "github_comment_id": 900,
                       "github_thread_id": "thread-900"})
        plan1 = discussions.plan_discussion_sync(
            {"version": discussions.MAP_SCHEMA, "entities": [entity]},
            mr_iid=7, pr_number=1, source_revision=next_revision,
            discussions=raw,
            file_lines=export.anchored_file_lines(
                self.repo, next_revision, raw))
        action = plan1["actions"][0]
        self.assertTrue(action["outdated"])
        self.assertEqual(action["anchor"]["line_hash"],
                         discussions.content_hash("feature"))


if __name__ == "__main__":
    raise SystemExit(unittest.main())
