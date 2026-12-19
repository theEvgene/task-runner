"""Offline end-to-end refresh/discussions mirror regression tests.

Everything runs through the real signed queue fixture: Lenovo export ->
Dell refresh importer -> GitHub double. No live network or service.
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

from mirror_fixture import (BASE_BRANCH, FEATURE_BRANCH, MR_IID, Workspace,
                            fixture_worker_cwd, git, run)  # noqa: E402
import mirror_mr_discussions as discussions  # noqa: E402
import mirror_mr_utf8 as utf8  # noqa: E402


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def refresh_cli(ws: Workspace, state_path: Path, receipt_path: Path, *,
                subcommand: str = "refresh", discussions_arg: str = "open",
                mode: str | None = None, map_path: Path | None = None):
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
        cmd += ["--discussions", discussions_arg]
    proc = run(cmd, env=ws.env())
    receipt = read_json(receipt_path) if receipt_path.is_file() else None
    state = read_json(state_path) if state_path.is_file() else None
    return proc, receipt, state


def refresh_round(ws: Workspace, *, subcommand: str = "refresh",
                  discussions_arg: str = "open", mode: str | None = None,
                  state_name: str = "refresh-state.json",
                  receipt_name: str = "refresh-receipt.json",
                  map_path: Path | None = None):
    state_path = ws.root / state_name
    receipt_path = ws.root / receipt_name
    kwargs = {"subcommand": subcommand, "discussions_arg": discussions_arg,
              "mode": mode, "map_path": map_path}
    proc, receipt, state = refresh_cli(
        ws, state_path, receipt_path, **kwargs)
    job_proc = None
    if proc.returncode == 3 and state and state.get("jobId"):
        _, job_proc = ws.run_job(state["jobId"])
        if job_proc.returncode == 0:
            proc, receipt, state = refresh_cli(
                ws, state_path, receipt_path, **kwargs)
    return proc, receipt, state, job_proc, state_path, receipt_path


def map_file(ws: Workspace, map_path: Path | None = None) -> Path:
    return map_path or (ws.root / "discussions-map.json")


def github_comments(ws: Workspace) -> dict:
    state = read_json(ws.github_state)
    record = next(iter(state["prs"].values()))
    return record.get("comments") or {}


def set_mr(ws: Workspace, **changes) -> None:
    state = read_json(ws.gitlab_state)
    state["mrs"][str(MR_IID)].update(changes)
    write_json(ws.gitlab_state, state)


class RefreshHappyPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_refresh_syncs_cyrillic_markdown_and_summary_without_corruption(self) -> None:
        """Lenovo -> signed queue -> Dell -> GitHub preserves exact UTF-8 text;
        GitLab fixture bytes stay untouched and the required table is returned."""

        self.ws.extra_env.update({
            "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251", "LANG": "C"})
        title = "Добавить «функцию»\nс цитатой"
        description = ("## Описание\n\n- **жирный** текст\n"
                       "- цитата: «Привет»\n\n```python\nprint(\"ok\")\n```")
        body = "Первое замечание: **важно**\n> цитата «да»\n- список"
        set_mr(self.ws, title=title, description=description, draft=True,
               discussions=[{"id": "disc-1", "notes": [{
                   "id": 101, "body": body,
                   "position": {"new_path": "work.txt", "new_line": 2}}]}])
        gitlab_before = self.ws.gitlab_state.read_bytes()
        proc, receipt, state, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["verdict"], "refreshed")
        self.assertEqual(receipt["reason"], "refreshed")
        self.assertEqual(receipt["provenance"], "fixture")
        summary = receipt["summary"]
        for label in (f"MR !{MR_IID} -> PR #1", "База", "Ветка",
                      "Заголовок", "Описание", "Открытые обсуждения",
                      "Сообщения в них", "Устаревшие копии",
                      "Повторное ревью"):
            self.assertIn(label, summary["table"])
        self.assertEqual(summary["openDiscussions"], 1)
        self.assertEqual(summary["openNotes"], 1)
        self.assertEqual(summary["outdatedCopies"], 0)
        self.assertEqual(summary["title"], title)
        self.assertEqual(summary["description"], description)
        self.assertTrue(summary["draft"])
        gh = read_json(self.ws.github_state)
        self.assertEqual(len(gh["prs"]), 1)
        pr = next(iter(gh["prs"].values()))
        self.assertEqual(pr["title"], title)
        self.assertIn(description, pr["body"])
        self.assertTrue(pr["isDraft"])
        comments = pr["comments"]
        self.assertEqual(len(comments), 1)
        comment = next(iter(comments.values()))
        self.assertEqual(comment["body"].partition("\n\n<!-- mirror-mr:")[0], body)
        self.assertEqual(comment["path"], "work.txt")
        self.assertEqual(comment["line"], 2)
        combined = (self.ws.github_state.read_text(encoding="utf-8")
                    + self.ws.root.joinpath("discussions-map.json")
                    .read_text(encoding="utf-8")
                    + json.dumps(receipt, ensure_ascii=False))
        self.assertNotIn(utf8.REPLACEMENT, combined)
        mapping = read_json(self.ws.root / "discussions-map.json")
        self.assertEqual(mapping["version"], discussions.MAP_SCHEMA)
        entity = mapping["entities"][0]
        for field in discussions.REQUIRED_ENTITY_FIELDS:
            self.assertIn(field, entity)
        self.assertEqual(entity["state"], "active")
        import hashlib
        self.assertEqual(entity["content_hash"],
                         hashlib.sha256(body.encode("utf-8")).hexdigest())
        self.assertEqual(self.ws.gitlab_state.read_bytes(), gitlab_before)
        heads = git("ls-remote", "--heads", str(self.ws.github_origin))
        self.assertIn(self.ws.base, heads)
        self.assertIn(self.ws.feature, heads)
        self.assertIsNone(state["jobId"])

    def test_replacement_character_refuses_before_any_github_write(self) -> None:
        set_mr(self.ws, title="Плохой \ufffd заголовок")
        gitlab_before = self.ws.gitlab_state.read_bytes()
        proc, receipt, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(receipt["verdict"], "mismatch")
        self.assertEqual(receipt["reason"], "encoding-corrupted")
        self.assertIsNone(receipt["prUrl"])
        self.assertEqual(read_json(self.ws.github_state)["prs"], {})
        self.assertEqual(git("ls-remote", "--heads", str(self.ws.github_origin)), "")
        self.assertEqual(self.ws.gitlab_state.read_bytes(), gitlab_before)


class RefreshDiffAndModesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_diff_states_branch_sync_outdated_and_reopen(self) -> None:
        files = {"work.txt": ["base", "feature"]}
        set_mr(self.ws, file_lines=files, discussions=[
            {"id": "d1", "notes": [
                {"id": 201, "body": "root тело", "position": {
                    "new_path": "work.txt", "new_line": 2}},
                {"id": 202, "body": "reply тело"}]}])
        proc, receipt, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(github_comments(self.ws)), 2)
        map_path = map_file(self.ws)
        first_map = read_json(map_path)
        root_before = next(e for e in first_map["entities"]
                           if e["gitlab_note_id"] == 201)
        original_hash = root_before["anchor"]["line_hash"]

        # Advance both branches, edit the root, add a reply and a new discussion,
        # and change the anchored line: one refresh performs update/add/create/
        # noop and marks the outdated copy without moving its anchor.
        git("checkout", "-q", FEATURE_BRANCH, cwd=self.ws.lenovo)
        (self.ws.lenovo / "feature2.txt").write_text("f2\n", encoding="utf-8")
        git("add", "feature2.txt", cwd=self.ws.lenovo)
        git("commit", "-qm", "feature2", cwd=self.ws.lenovo)
        git("push", "-q", "origin", FEATURE_BRANCH, cwd=self.ws.lenovo)
        new_feature = git("rev-parse", "--verify", FEATURE_BRANCH,
                          cwd=self.ws.lenovo)
        git("checkout", "-q", BASE_BRANCH, cwd=self.ws.lenovo)
        (self.ws.lenovo / "base2.txt").write_text("b2\n", encoding="utf-8")
        git("add", "base2.txt", cwd=self.ws.lenovo)
        git("commit", "-qm", "base2", cwd=self.ws.lenovo)
        git("push", "-q", "origin", BASE_BRANCH, cwd=self.ws.lenovo)
        new_base = git("rev-parse", "--verify", BASE_BRANCH,
                       cwd=self.ws.lenovo)
        git("checkout", "-q", FEATURE_BRANCH, cwd=self.ws.lenovo)
        gstate = read_json(self.ws.gitlab_state)
        gstate["liveTips"][BASE_BRANCH] = new_base
        gstate["mrs"][str(MR_IID)].update({
            "source_sha": new_feature, "target_sha": new_base,
            "title": "Обновлённый заголовок", "description": "Новое описание"})
        gstate["mrs"][str(MR_IID)]["file_lines"] = {
            "work.txt": ["base", "feature changed", "extra"]}
        gstate["mrs"][str(MR_IID)]["discussions"] = [
            {"id": "d1", "notes": [
                {"id": 201, "body": "root изменён", "position": {
                    "new_path": "work.txt", "new_line": 2}},
                {"id": 202, "body": "reply тело"},
                {"id": 203, "body": "второй reply"}]},
            {"id": "d2", "notes": [
                {"id": 301, "body": "new discussion тело"}]}]
        write_json(self.ws.gitlab_state, gstate)
        proc2, receipt2, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        actions = receipt2["summary"]["actions"]
        for op in ("update", "add_reply", "create", "noop"):
            self.assertGreaterEqual(actions[op], 1, actions)
        self.assertGreaterEqual(receipt2["summary"]["outdatedCopies"], 1)
        self.assertEqual(receipt2["summary"]["title"], "Обновлённый заголовок")
        pr = next(iter(read_json(self.ws.github_state)["prs"].values()))
        self.assertEqual(pr["title"], "Обновлённый заголовок")
        self.assertIn("Новое описание", pr["body"])
        comments = github_comments(self.ws)
        self.assertEqual(len(comments), 4)
        outdated = [c for c in comments.values()
                    if "root изменён" in c["body"]]
        self.assertEqual(len(outdated), 1)
        self.assertIn("Outdated mirror copy", outdated[0]["body"])
        self.assertIn("work.txt:2", outdated[0]["body"])
        self.assertEqual(outdated[0]["path"], "work.txt")
        self.assertEqual(outdated[0]["line"], 2)
        mapping = read_json(map_path)
        root_after = next(e for e in mapping["entities"]
                          if e["gitlab_note_id"] == 201)
        self.assertEqual(root_after["anchor"]["line"], 2)
        self.assertEqual(root_after["anchor"]["line_hash"], original_hash)
        self.assertTrue(root_after["outdated"])
        heads = git("ls-remote", "--heads", str(self.ws.github_origin))
        self.assertIn(new_base, heads)
        self.assertIn(new_feature, heads)

        # Resolve d1: open-only deletes its copies, d2 stays open.
        gstate = read_json(self.ws.gitlab_state)
        gstate["mrs"][str(MR_IID)]["discussions"][0]["resolved"] = True
        write_json(self.ws.gitlab_state, gstate)
        proc3, _, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertEqual(len(github_comments(self.ws)), 1)
        deleted = [e for e in read_json(map_path)["entities"]
                   if e["gitlab_note_id"] in (201, 202, 203)]
        self.assertTrue(all(e["state"] == "deleted" for e in deleted))

        # Reopen d1: deleted copies are recreated and rebound in mapping.
        gstate = read_json(self.ws.gitlab_state)
        gstate["mrs"][str(MR_IID)]["discussions"][0]["resolved"] = False
        write_json(self.ws.gitlab_state, gstate)
        proc4, receipt4, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc4.returncode, 0, proc4.stderr)
        self.assertEqual(receipt4["summary"]["actions"]["restore"], 3)
        self.assertEqual(len(github_comments(self.ws)), 4)
        restored = [e for e in read_json(map_path)["entities"]
                    if e["gitlab_note_id"] in (201, 202, 203)]
        self.assertTrue(all(e["state"] == "active" for e in restored))

    def test_deleted_line_with_replacement_mirrors_left_at_old_location(self) -> None:
        set_mr(self.ws, file_lines={"work.txt": ["base", "feature", "replacement"]},
               discussions=[{"id": "d1", "notes": [{
                   "id": 701, "body": "deleted line note",
                   "position": {"old_path": "work.txt", "new_path": "work.txt",
                                "old_line": 3, "new_line": None}}]}])
        proc, receipt, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        comments = github_comments(self.ws)
        self.assertEqual(len(comments), 1)
        comment = next(iter(comments.values()))
        self.assertEqual((comment["path"], comment["line"], comment["side"]),
                         ("work.txt", 3, "LEFT"))
        self.assertTrue(comment["outdated"])
        self.assertIn("Outdated mirror copy", comment["body"])
        self.assertIn("work.txt:3", comment["body"])
        entity = read_json(map_file(self.ws))["entities"][0]
        self.assertEqual((entity["anchor"]["path"], entity["anchor"]["line"],
                          entity["anchor"]["side"]),
                         ("work.txt", 3, "LEFT"))

    def test_review_hides_while_open_only_deletes_and_local_stays(self) -> None:
        set_mr(self.ws, discussions=[{"id": "d1", "notes": [
            {"id": 501, "body": "будет решено"}]}])
        proc, _, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        gh = read_json(self.ws.github_state)
        pr = next(iter(gh["prs"].values()))
        pr["comments"]["9999"] = {
            "id": 9999, "comment_id": 9999, "thread_id": "issue-thread-9999",
            "body": "local unreviewed comment", "path": None, "line": None,
            "outdated": False, "hidden": False, "is_review": False,
            "author": "local-reviewer"}
        write_json(self.ws.github_state, gh)
        set_mr(self.ws, discussions=[{"id": "d1", "resolved": True, "notes": [
            {"id": 501, "body": "будет решено"}]}])
        proc2, receipt2, _, _, _, _ = refresh_round(
            self.ws, subcommand="discussions", mode="review",
            state_name="review-state.json", receipt_name="review-receipt.json")
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["summary"]["actions"]["hide"], 1)
        self.assertEqual(receipt2["summary"]["localPreserved"], 1)
        comments = github_comments(self.ws)
        mapped = next(c for cid, c in comments.items() if cid != "9999")
        self.assertTrue(mapped["hidden"])
        self.assertTrue(comments["9999"].get("hidden") is False)
        self.assertEqual(comments["9999"]["body"], "local unreviewed comment")
        proc3, receipt3, _, _, _, _ = refresh_round(
            self.ws, subcommand="discussions", mode="open-only",
            state_name="open-state.json", receipt_name="open-receipt.json")
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        self.assertEqual(receipt3["summary"]["actions"]["delete"], 1)
        self.assertEqual(receipt3["summary"]["localPreserved"], 1)
        comments3 = github_comments(self.ws)
        self.assertEqual(list(comments3.keys()), ["9999"])
        self.assertEqual(comments3["9999"]["body"], "local unreviewed comment")


class RefreshRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def test_partial_discussion_failure_checkpoints_and_resumes_same_job(self) -> None:
        set_mr(self.ws, discussions=[
            {"id": "ok", "notes": [{"id": 601, "body": "first ok"}]},
            {"id": "bad", "notes": [{"id": 602, "body": "FAIL_ME second"}]}])
        self.ws.extra_env["MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS"] = "FAIL_ME"
        proc, receipt, state, _, state_path, receipt_path = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(receipt["reason"], "discussion-sync-partial")
        self.assertEqual(receipt["verdict"], "unknown")
        job_id = state["jobId"]
        self.assertTrue(job_id)
        self.assertEqual(len(github_comments(self.ws)), 1)
        mapping = read_json(map_file(self.ws))
        self.assertEqual(len(mapping["entities"]), 2)
        self.assertEqual(mapping["entities"][1]["state"], "pending")
        self.assertEqual(mapping["entities"][0]["gitlab_note_id"], 601)
        self.assertEqual(mapping["entities"][0]["state"], "active")
        self.ws.extra_env.pop("MIRROR_FIXTURE_FAIL_DISCUSSION_CONTAINS")
        proc2, receipt2, state2 = refresh_cli(
            self.ws, state_path, receipt_path)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(receipt2["verdict"], "refreshed")
        self.assertEqual(len(github_comments(self.ws)), 2)
        self.assertEqual(len(read_json(map_file(self.ws))["entities"]), 2)
        self.assertIsNone(state2["jobId"])
        self.assertEqual(state2["mrUrl"], state["mrUrl"])

    def test_idempotent_rerun_is_noop_without_duplicates(self) -> None:
        set_mr(self.ws, discussions=[{"id": "d1", "notes": [
            {"id": 701, "body": "стабильное тело"}]}])
        proc, _, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        map_before = map_file(self.ws).read_bytes()
        proc2, receipt2, _, _, _, _ = refresh_round(self.ws)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        summary = receipt2["summary"]
        self.assertFalse(summary["changed"])
        self.assertFalse(summary["needsReReview"])
        self.assertEqual(summary["actions"]["noop"], 1)
        for name in ("create", "add_reply", "update", "delete", "hide",
                     "restore"):
            self.assertEqual(summary["actions"][name], 0)
        gh = read_json(self.ws.github_state)
        self.assertEqual(len(gh["prs"]), 1)
        self.assertEqual(len(github_comments(self.ws)), 1)
        self.assertEqual(map_file(self.ws).read_bytes(), map_before)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
