"""Regression tests for publish PR metadata sync (open and history modes)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
with mock.patch.object(sys, "path", [str(SCRIPTS_DIR), *sys.path]):
    import dell_mirror_publish  # noqa: E402
    import dell_mr_history_publish  # noqa: E402


class _GithubError(RuntimeError):
    pass


def _make_github_mock(pr: dict) -> tuple[SimpleNamespace, list[dict]]:
    updates: list[dict] = []

    def find_open_pr(repo: str, head: str, base: str) -> dict | None:
        if pr["headRefName"] == head and pr["baseRefName"] == base:
            return pr
        return None

    def update_pr(repo: str, url: str, *, title: str | None = None, body: str | None = None,
                  expected_pr: dict | None = None) -> dict:
        updates.append({
            "repo": repo,
            "url": url,
            "title": title,
            "body": body,
            "expected_pr": expected_pr,
        })
        if title is not None:
            pr["title"] = title
        if body is not None:
            pr["body"] = body
        return pr

    def read_pr(url: str) -> dict:
        return dict(pr)

    def mirror_refs(repo_dir: Path, remote: str = "origin") -> dict[str, str]:
        return {
            pr["headRefName"]: pr["headRefOid"].lower(),
            pr["baseRefName"]: pr["baseRefOid"].lower(),
        }

    gh = SimpleNamespace(
        GithubError=_GithubError,
        find_open_pr=find_open_pr,
        update_pr=update_pr,
        read_pr=read_pr,
        mirror_refs=mirror_refs,
    )
    return gh, updates


class TestPublishMetadataSync(unittest.TestCase):
    def _open_case(self, drift: bool) -> tuple[dict, dict]:
        state = {
            "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/42",
            "sourceBranch": "feat/cyrillic",
            "targetBranch": "main",
            "sourceSha": "a" * 40,
            "targetSha": "b" * 40,
            "title": "feat: Исправить заголовок",
            "description": "Описание на русском\n\n- Пункт 1",
        }
        expected_body = (
            f"Mirror of {state['mrUrl']}\n\n"
            f"Source: {state['sourceBranch']}@{state['sourceSha']}\n"
            f"Target: {state['targetBranch']}@{state['targetSha']}\n\n"
            f"{state['description']}"
        ).strip() + "\n"
        pr = {
            "url": "https://github.com/org/repo/pull/7",
            "number": 7,
            "state": "open",
            "title": "feat: ?????" if drift else state["title"],
            "body": (
                f"Mirror of {state['mrUrl']}\n\nstale body\n"
                if drift
                else expected_body
            ),
            "headRefName": state["sourceBranch"],
            "baseRefName": state["targetBranch"],
            "headRefOid": state["sourceSha"],
            "baseRefOid": state["targetSha"],
        }
        return state, pr

    def _history_case(self, drift: bool) -> tuple[dict, dict, dict]:
        state = {
            "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/42",
            "mrIid": 42,
            "headRef": "mirror/mr-42-head",
            "baseRef": "mirror/mr-42-base",
            "chosenSha": "c" * 40,
            "baseSha": "d" * 40,
            "headSha": "c" * 40,
            "squashSha": None,
            "representation": "merge",
            "title": "feat: История на русском",
            "description": "Многострочное описание\n\nВторой абзац",
        }
        exported = {"authoritativeDigest": "e" * 64, "authoritativeFiles": ["a.py"]}
        pr = {
            "url": "https://github.com/org/repo/pull/8",
            "number": 8,
            "state": "open",
            "title": "stale title" if drift else dell_mr_history_publish.history_title(state),
            "body": (
                f"Review copy of {state['mrUrl']} (merged, historical).\n\nstale body\n"
                if drift
                else dell_mr_history_publish.history_body(state, exported)
            ),
            "headRefName": state["headRef"],
            "baseRefName": state["baseRef"],
            "headRefOid": state["chosenSha"],
            "baseRefOid": state["baseSha"],
        }
        return state, exported, pr

    def test_adopt_or_create_metadata_sync(self):
        for mode in ("open", "history"):
            for drift in (True, False):
                with self.subTest(mode=mode, drift=drift):
                    if mode == "open":
                        state, pr = self._open_case(drift)
                        exported = None
                    else:
                        state, exported, pr = self._history_case(drift)
                    gh, updates = _make_github_mock(pr)
                    if mode == "open":
                        result = dell_mirror_publish.adopt_or_create(gh, Path("."), "org/repo", state)
                    else:
                        with mock.patch.object(
                            dell_mr_history_publish,
                            "diff_digest",
                            return_value=(exported["authoritativeDigest"], exported["authoritativeFiles"]),
                        ):
                            result = dell_mr_history_publish.adopt_or_create_history(
                                gh, Path("."), "org/repo", state, exported
                            )
                    self.assertTrue(result.get("reconciled"))
                    self.assertEqual(len(updates), 1 if drift else 0)
                    if drift:
                        self.assertIsInstance(updates[0]["expected_pr"], dict)
                        self.assertEqual(updates[0]["expected_pr"].get("number"), pr["number"])
                        self.assertEqual(updates[0]["expected_pr"].get("headRefName"), pr["headRefName"])
                        self.assertEqual(updates[0]["expected_pr"].get("baseRefName"), pr["baseRefName"])
                    if mode == "open":
                        self.assertEqual(pr["title"], state["title"])
                        self.assertIn(f"Source: {state['sourceBranch']}@{state['sourceSha']}", pr["body"])
                        self.assertIn(state["description"], pr["body"])
                    else:
                        self.assertEqual(pr["title"], dell_mr_history_publish.history_title(state))
                        self.assertEqual(pr["body"], dell_mr_history_publish.history_body(state, exported))

    def test_adopt_or_create_no_write_on_wrong_marker_number_or_repo(self):
        for mode in ("open", "history"):
            for mismatch in ("wrong_marker", "wrong_number", "wrong_repo"):
                with self.subTest(mode=mode, mismatch=mismatch):
                    if mode == "open":
                        state, pr = self._open_case(drift=True)
                        exported = None
                        stop_cls = dell_mirror_publish.Stop
                    else:
                        state, exported, pr = self._history_case(drift=True)
                        stop_cls = dell_mr_history_publish.Stop

                    if mismatch == "wrong_marker":
                        if mode == "open":
                            pr["body"] = (
                                "Mirror of https://gitlab.example/group/repo/-/merge_requests/999\n\n"
                                f"Mirror of {state['mrUrl']}\nstale\n"
                            )
                        else:
                            pr["body"] = (
                                "Review copy of https://gitlab.example/group/repo/-/merge_requests/999 "
                                "(merged, historical).\n\n"
                                f"Review copy of {state['mrUrl']} (merged, historical).\nstale\n"
                            )
                    elif mismatch == "wrong_number":
                        state["prNumber"] = 999
                        state["prUrl"] = "https://github.com/org/repo/pull/999"
                    elif mismatch == "wrong_repo":
                        pr["url"] = "https://github.com/other-org/other-repo/pull/7"

                    gh, updates = _make_github_mock(pr)
                    with self.assertRaises(stop_cls):
                        if mode == "open":
                            dell_mirror_publish.adopt_or_create(gh, Path("."), "org/repo", state)
                        else:
                            with mock.patch.object(
                                dell_mr_history_publish,
                                "diff_digest",
                                return_value=(exported["authoritativeDigest"], exported["authoritativeFiles"]),
                            ):
                                dell_mr_history_publish.adopt_or_create_history(
                                    gh, Path("."), "org/repo", state, exported
                                )
                    self.assertEqual(updates, [])


if __name__ == "__main__":
    unittest.main()
