"""Production github_ops contracts: readback metadata, comment coordinates, stdin.

Offline only: the production module is loaded directly and its subprocess seam
is replaced with in-memory doubles. No GitHub or network call is made.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_contract", SCRIPTS / "github_ops.py")
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

import dell_mirror_refresh as refresh  # noqa: E402
from mirror_mr_common import Stop  # noqa: E402

REPO = "o/r"
PR_NUMBER = 1
URL = "https://github.invalid/o/r/pull/1"
HEAD = "a" * 40
BASE = "b" * 40
OLD_COMMIT = "c" * 40
NEW_COMMIT = "d" * 40
MR_URL = "https://gitlab.invalid/g/p/-/merge_requests/7"


def pr_record(**changes) -> dict:
    record = {
        "url": URL, "number": 1, "state": "open", "title": "old title",
        "body": "old body", "isDraft": False, "headRefName": "feature",
        "baseRefName": "base", "headRefOid": HEAD, "baseRefOid": BASE,
    }
    record.update(changes)
    return record


class PrGhServer:
    def __init__(self, reads: list[dict]) -> None:
        self.reads = list(reads)
        self.writes: list[tuple] = []
        self.body_files: list[bytes] = []

    def __call__(self, *args: str, input_text: str | None = None, **kwargs) -> str:
        del kwargs
        self.writes.append(args)
        if args[:2] == ("pr", "view"):
            if not self.reads:
                raise AssertionError(f"unexpected extra pr view: {args!r}")
            return json.dumps(self.reads.pop(0))
        if args[:2] == ("pr", "edit"):
            if "--body-file" in args:
                body_target = args[args.index("--body-file") + 1]
                if body_target == "-":
                    self.body_files.append((input_text or "").encode("utf-8"))
                else:
                    self.body_files.append(Path(body_target).read_bytes())
            return ""
        if args[:2] == ("pr", "ready"):
            return ""
        raise AssertionError(f"unexpected gh call: {args!r}")


class UpdatePrReadbackTests(unittest.TestCase):
    def test_exact_final_read_is_validated_and_returned(self) -> None:
        final = pr_record(title="new title", body="new body  \n\n",
                          isDraft=True)
        server = PrGhServer([pr_record(), final])
        with patch.object(github_ops, "_gh", server):
            record = github_ops.update_pr(
                REPO, URL, title="new title", body="new body  \n\n",
                base="base", head="feature", draft=True,
                head_oid=HEAD, base_oid=BASE)
        self.assertEqual(record, final)
        self.assertEqual(len([call for call in server.writes
                              if call[:2] == ("pr", "view")]), 2)
        self.assertEqual(server.body_files, ["new body  \n\n".encode("utf-8")])
        self.assertIn(("pr", "ready", URL, "--undo"), server.writes)
        body_call = next(call for call in server.writes
                         if call[:2] == ("pr", "edit")
                         and "--body-file" in call)
        self.assertEqual(body_call[body_call.index("--body-file") + 1], "-")

    def test_stale_or_unproven_final_readback_raises(self) -> None:
        desired = pr_record(title="new title", body="new body",
                            isDraft=True)
        mutations = [
            {"state": "closed"},
            {"state": "merged"},
            {"isDraft": False},
            {"isDraft": None},
            {"title": "stale title"},
            {"body": "stale body"},
            {"headRefName": "other-head"},
            {"baseRefName": "other-base"},
            {"headRefOid": "e" * 40},
            {"baseRefOid": "f" * 40},
            {"url": "https://github.invalid/o/r/pull/2"},
            {"number": 2},
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                final = dict(desired)
                final.update(mutation)
                if mutation.get("isDraft", True) is None:
                    final["isDraft"] = None
                server = PrGhServer([pr_record(), final])
                with patch.object(github_ops, "_gh", server):
                    with self.assertRaises(github_ops.GithubError):
                        github_ops.update_pr(
                            REPO, URL, title="new title", body="new body",
                            base="base", head="feature", draft=True,
                            head_oid=HEAD, base_oid=BASE)
                self.assertEqual(server.reads, [])
                self.assertEqual(len([call for call in server.writes
                                      if call[:2] == ("pr", "view")]), 2)

    def test_closed_initial_pr_refuses_before_any_write(self) -> None:
        server = PrGhServer([pr_record(state="closed"), pr_record()])
        with patch.object(github_ops, "_gh", server):
            with self.assertRaises(github_ops.GithubError):
                github_ops.update_pr(
                    REPO, URL, title="new title", body="new body",
                    base="base", head="feature", draft=True,
                    head_oid=HEAD, base_oid=BASE)
        self.assertEqual(server.writes, [("pr", "view", URL, "--json",
                                          "url,number,state,title,body,isDraft,"
                                          "headRefName,headRefOid,baseRefName,"
                                          "baseRefOid")])

    def test_sync_metadata_stops_unknown_on_stale_production_readback(self) -> None:
        marker = f"Mirror of {MR_URL}"
        before = pr_record(
            body=f"{marker}\n\nSource: feature@{HEAD}\nTarget: base@{BASE}\n\n"
                 "old body")
        stale = pr_record(
            body=f"{marker}\n\nSource: feature@{HEAD}\nTarget: base@{BASE}\n\n"
                 "new description  \n\n",
            title="new title", isDraft=True, state="closed")
        state = {"mrUrl": MR_URL, "sourceBranch": "feature",
                 "targetBranch": "base", "sourceSha": HEAD,
                 "targetSha": BASE, "title": "new title",
                 "description": "new description  \n\n", "draft": True,
                 "prUrl": URL}
        server = PrGhServer([before, before, stale])
        with patch.object(github_ops, "_gh", server):
            with self.assertRaises(Stop) as caught:
                refresh.sync_metadata(github_ops, REPO, state,
                                      {"draft": True}, {"entities": []})
        self.assertEqual(
            (caught.exception.reason, caught.exception.verdict,
             caught.exception.code),
            ("pr-write-unknown", "unknown", 3))
        self.assertEqual(len([call for call in server.writes
                              if call[:2] == ("pr", "view")]), 3)


class CommentMetadataTests(unittest.TestCase):
    def _review_row(self, **changes) -> dict:
        row = {
            "id": 21, "node_id": "PRRC_21", "body": "marked body",
            "path": "src/a.py", "line": 6, "original_line": 5,
            "position": 12, "original_position": 4, "side": "RIGHT",
            "commit_id": NEW_COMMIT, "original_commit_id": OLD_COMMIT,
            "outdated": False, "user": {"login": "mirror-fixture"},
        }
        row.update(changes)
        return row

    def _issue_row(self, **changes) -> dict:
        row = {"id": 31, "node_id": "IC_31", "body": "issue body",
               "user": {"login": "mirror-fixture"}, "outdated": False}
        row.update(changes)
        return row

    def test_list_records_preserve_original_line_position_and_commit(self) -> None:
        review = self._review_row()
        issue = self._issue_row()

        def fake_gh(*args, **kwargs):
            del kwargs
            if args[:3] == ("api", "--paginate", "--slurp"):
                if args[3].endswith("/pulls/1/comments"):
                    return json.dumps([[review]])
                if args[3].endswith("/issues/1/comments"):
                    return json.dumps([[issue]])
            raise AssertionError(f"unexpected gh call: {args!r}")

        with patch.object(github_ops, "_gh", fake_gh):
            rows = github_ops.list_pr_comments(REPO, PR_NUMBER)
        moved = next(row for row in rows if row["id"] == 21)
        self.assertEqual(
            (moved["line"], moved["original_line"],
             moved["original_position"], moved["commit_id"],
             moved["original_commit_id"]),
            (6, 5, 4, NEW_COMMIT, OLD_COMMIT))
        plain = next(row for row in rows if row["id"] == 31)
        self.assertIsNone(plain["original_line"])
        self.assertIsNone(plain["original_position"])
        self.assertIsNone(plain["original_commit_id"])

    def test_create_reply_and_patch_preserve_original_coordinates(self) -> None:
        original = self._review_row(id=9, body="old body", line=5,
                                    original_line=5, original_position=4)
        moved = self._review_row(id=9, body="new body")

        def fake_gh(*args, **kwargs):
            if args[:3] == ("api", "--paginate", "--slurp"):
                if args[3].endswith("/pulls/1/comments"):
                    return json.dumps([[original]])
                return json.dumps([[]])
            if args[:3] == ("api", "--method", "POST"):
                payload = json.loads(kwargs["input_text"])
                if payload.get("in_reply_to"):
                    return json.dumps(self._review_row(
                        id=22, in_reply_to_id=21))
                return json.dumps(self._review_row(id=21))
            if args[:3] == ("api", "--method", "PATCH"):
                return json.dumps(moved)
            raise AssertionError(f"unexpected gh call: {args!r}")

        with patch.object(github_ops, "_gh", fake_gh):
            created = github_ops.create_discussion_comment(
                REPO, PR_NUMBER, "marked body", path="src/a.py", line=6,
                commit_id=NEW_COMMIT)
            replied = github_ops.reply_to_discussion_comment(
                REPO, PR_NUMBER, "gh-thread-21", 21, "reply body")
            updated = github_ops.update_discussion_comment(
                REPO, PR_NUMBER, 9, "new body", thread_id="gh-thread-9")
        for record in (created, replied, updated):
            self.assertEqual(record["original_line"], 5)
            self.assertEqual(record["original_position"], 4)
            self.assertEqual(record["original_commit_id"], OLD_COMMIT)


class StdinWriteTests(unittest.TestCase):
    def test_read_pr_requests_body_field(self) -> None:
        payload = pr_record(title="feat: заголовок", body="Описание\n\nстрока 2")
        with patch.object(
            github_ops, "_gh", return_value=json.dumps(payload, ensure_ascii=False)
        ) as gh_mock:
            record = github_ops.read_pr(URL)

        self.assertEqual(record["body"], "Описание\n\nстрока 2")
        args = gh_mock.call_args[0]
        self.assertIn("--json", args)
        self.assertIn("body", args[args.index("--json") + 1].split(","))

    def test_create_pr_passes_body_via_utf8_stdin(self) -> None:
        title = "feat(LEL-4421): поддержка кириллицы"
        body = "Первая строка\r\n\n- пункт 1\r\n- пункт 2\n"
        readback = pr_record(title=title, body=body)
        calls: list[tuple[list[str], dict]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            out_text = (URL if cmd[1:3] == ["pr", "create"]
                        else json.dumps(readback, ensure_ascii=False))
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 0, out_text, "")
            return subprocess.CompletedProcess(
                cmd, 0, out_text.encode("utf-8"), b"")

        with patch.object(github_ops.subprocess, "run", side_effect=fake_run):
            record = github_ops.create_pr(REPO, title, body, "base", "feature")

        self.assertEqual(record["url"], URL)
        self.assertEqual(record["body"], body)
        create_cmd, create_kwargs = calls[0]
        self.assertEqual(create_cmd[:3], ["gh", "pr", "create"])
        self.assertIn("--body-file", create_cmd)
        self.assertEqual(create_cmd[create_cmd.index("--body-file") + 1], "-")
        raw_input = create_kwargs.get("input")
        stdin_bytes = (raw_input.encode("utf-8")
                       if isinstance(raw_input, str) else raw_input)
        self.assertEqual(stdin_bytes, body.encode("utf-8"))

    def test_update_pr_passes_mixed_lf_crlf_body_via_utf8_stdin(self) -> None:
        title = "feat(LEL-4421): обновление кириллицы"
        body = "Первая строка\r\n\n- пункт 1\r\n- пункт 2\n"
        initial = pr_record(title="old", body="old", isDraft=False)
        final = pr_record(title=title, body=body, isDraft=False)
        calls: list[tuple[list[str], dict]] = []
        views = [initial, final]

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            if cmd[1:3] == ["pr", "view"]:
                out_text = json.dumps(views.pop(0), ensure_ascii=False)
            elif cmd[1:3] == ["pr", "edit"]:
                out_text = ""
            else:
                raise AssertionError(f"unexpected gh cmd: {cmd!r}")
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 0, out_text, "")
            return subprocess.CompletedProcess(
                cmd, 0, out_text.encode("utf-8"), b"")

        with patch.object(github_ops.subprocess, "run", side_effect=fake_run):
            record = github_ops.update_pr(
                REPO, URL, title=title, body=body,
                base="base", head="feature", draft=False,
                head_oid=HEAD, base_oid=BASE)

        self.assertEqual(record, final)
        edit_calls = [(cmd, kw) for cmd, kw in calls
                      if cmd[1:3] == ["pr", "edit"] and "--body-file" in cmd]
        self.assertEqual(len(edit_calls), 1)
        edit_cmd, edit_kwargs = edit_calls[0]
        self.assertEqual(edit_cmd[edit_cmd.index("--body-file") + 1], "-")
        raw_input = edit_kwargs.get("input")
        stdin_bytes = (raw_input.encode("utf-8")
                       if isinstance(raw_input, str) else raw_input)
        self.assertEqual(stdin_bytes, body.encode("utf-8"))

    def test_large_multiline_root_reply_patch_use_bounded_utf8_stdin(self) -> None:
        big = ("Первая строка с «кавычками»  \n\n"
               + ("0123456789abcdef" * 12 + "\n") * 190
               + "последняя строка  \n")
        self.assertGreater(len(big), 34000)
        review_row = {
            "id": 9, "node_id": "PRRC_9", "body": "old body",
            "path": "src/a.py", "line": 3, "original_line": 3,
            "original_position": 3, "side": "RIGHT",
            "commit_id": HEAD, "original_commit_id": HEAD,
            "outdated": False, "user": {"login": "mirror-fixture"},
        }
        calls: list[tuple[list[str], dict]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            if cmd[1] == "api" and "--paginate" in cmd:
                endpoint = cmd[4]
                pages = ([[review_row]] if endpoint.endswith("/pulls/1/comments")
                         else [[]])
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps(pages).encode("utf-8"), b"")
            self.assertIsInstance(kwargs["input"], bytes)
            payload = json.loads(kwargs["input"].decode("utf-8"))
            method = cmd[cmd.index("--method") + 1]
            endpoint = cmd[4]
            if method == "PATCH":
                row = dict(review_row, body=payload["body"])
            elif endpoint.endswith("/issues/1/comments"):
                row = {"id": 31, "body": payload["body"],
                       "user": {"login": "mirror-fixture"}}
            elif "in_reply_to" in payload:
                row = dict(review_row, id=22, body=payload["body"],
                           in_reply_to_id=payload["in_reply_to"])
            else:
                row = dict(review_row, id=21, body=payload["body"],
                           path=payload["path"], line=payload["line"],
                           original_line=payload["line"],
                           original_position=payload["line"])
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps(row).encode("utf-8"), b"")

        with patch.object(github_ops.subprocess, "run", fake_run):
            root = github_ops.create_discussion_comment(
                REPO, PR_NUMBER, big, path="src/a.py", line=3,
                commit_id=HEAD)
            reply = github_ops.reply_to_discussion_comment(
                REPO, PR_NUMBER, "gh-thread-21", 21, big)
            updated = github_ops.update_discussion_comment(
                REPO, PR_NUMBER, 9, big, thread_id="gh-thread-9")
            issue_root = github_ops.create_discussion_comment(
                REPO, PR_NUMBER, big)
            issue_reply = github_ops.reply_to_discussion_comment(
                REPO, PR_NUMBER, "issue-thread-31", 31, big)

        writes = [(cmd, kwargs) for cmd, kwargs in calls
                  if "--paginate" not in cmd]
        self.assertEqual(len(writes), 5)
        self.assertEqual(
            [cmd[4] for cmd, _ in writes],
            [f"repos/{REPO}/pulls/1/comments",
             f"repos/{REPO}/pulls/1/comments",
             f"repos/{REPO}/pulls/comments/9",
             f"repos/{REPO}/issues/1/comments",
             f"repos/{REPO}/issues/1/comments"])
        for cmd, kwargs in writes:
            self.assertEqual(cmd[0], "gh")
            self.assertIn("--input", cmd)
            self.assertEqual(cmd[cmd.index("--input") + 1], "-")
            self.assertNotIn(big, "".join(cmd))
            self.assertLess(sum(len(part) for part in cmd), 4096)
            self.assertIsInstance(kwargs["input"], bytes)
            payload = json.loads(kwargs["input"].decode("utf-8"))
            self.assertEqual(payload["body"], big)
        self.assertEqual(
            json.loads(writes[0][1]["input"].decode("utf-8"))["side"],
            "RIGHT")
        self.assertEqual(
            json.loads(writes[1][1]["input"].decode("utf-8"))["in_reply_to"],
            21)
        self.assertEqual(
            json.loads(writes[2][1]["input"].decode("utf-8")),
            {"body": big})
        for record in (root, reply, updated, issue_root, issue_reply):
            self.assertEqual(record["body"], big)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
