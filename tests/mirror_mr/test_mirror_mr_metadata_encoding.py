"""Regression tests for Cyrillic Lenovo export roundtrip and PR metadata sync."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dell_mirror_publish  # noqa: E402
import dell_mr_history_publish  # noqa: E402
import lenovo_mr_export  # noqa: E402
import lenovo_mr_history_export  # noqa: E402


class _FakeGithubError(RuntimeError):
    pass


class _FakeGithub:
    GithubError = _FakeGithubError

    def __init__(self, *, pr: dict | None = None, refs: dict | None = None):
        self._pr = dict(pr) if pr is not None else None
        self._refs = dict(refs or {})
        self.update_calls: list[dict] = []

    def find_open_pr(self, repo: str, head: str, base: str) -> dict | None:
        if self._pr is not None and self._pr.get("state") == "open":
            return dict(self._pr)
        return None

    def read_pr(self, url: str) -> dict:
        if self._pr is None or self._pr.get("url") != url:
            raise _FakeGithubError(f"unknown PR: {url}")
        return dict(self._pr)

    def update_pr(self, repo: str, url: str, *, title: str | None = None,
                  body: str | None = None, **kwargs) -> dict:
        self.update_calls.append({"repo": repo, "url": url, "title": title, "body": body})
        if self._pr is None or self._pr.get("url") != url:
            raise _FakeGithubError(f"unknown PR: {url}")
        if title is not None:
            self._pr["title"] = title
        if body is not None:
            self._pr["body"] = body
        return dict(self._pr)

    def create_pr(self, repo: str, title: str, body: str, base: str, head: str) -> dict:
        self._pr = {
            "url": f"https://github.com/{repo}/pull/1",
            "number": 1,
            "state": "open",
            "title": title,
            "body": body,
            "headRefName": head,
            "baseRefName": base,
            "headRefOid": self._refs.get(head, ""),
            "baseRefOid": self._refs.get(base, ""),
        }
        return dict(self._pr)

    def mirror_refs(self, mirror: Path) -> dict:
        return dict(self._refs)


class TestPublishMetadataSync(unittest.TestCase):
    def _open_state(self) -> dict:
        return {
            "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/42",
            "sourceBranch": "feat/cyrillic",
            "targetBranch": "main",
            "sourceSha": "a" * 40,
            "targetSha": "b" * 40,
            "title": "feat: Исправить заголовок",
            "description": "Описание на русском\n\n- Пункт 1",
        }

    def _history_state(self) -> tuple[dict, dict]:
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
        exported = {
            "authoritativeDigest": "e" * 64,
            "authoritativeFiles": ["a.py"],
        }
        return state, exported

    def test_adopt_or_create_updates_on_title_and_body_drift(self):
        state = self._open_state()
        pr = {
            "url": "https://github.com/org/repo/pull/7",
            "number": 7,
            "state": "open",
            "title": "feat: ?????",
            "body": "stale body",
            "headRefName": state["sourceBranch"],
            "baseRefName": state["targetBranch"],
            "headRefOid": state["sourceSha"],
            "baseRefOid": state["targetSha"],
        }
        github = _FakeGithub(pr=pr, refs={
            state["sourceBranch"]: state["sourceSha"],
            state["targetBranch"]: state["targetSha"],
        })
        result = dell_mirror_publish.adopt_or_create(
            github, Path("."), "org/repo", state)
        self.assertTrue(result.get("reconciled"))
        self.assertEqual(len(github.update_calls), 1)
        self.assertEqual(github._pr["title"], state["title"])
        self.assertIn(f"Source: {state['sourceBranch']}@{state['sourceSha']}",
                      github._pr["body"])
        self.assertIn(state["description"], github._pr["body"])

    def test_adopt_or_create_noop_when_metadata_matches(self):
        state = self._open_state()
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
            "title": state["title"],
            "body": expected_body,
            "headRefName": state["sourceBranch"],
            "baseRefName": state["targetBranch"],
            "headRefOid": state["sourceSha"],
            "baseRefOid": state["targetSha"],
        }
        github = _FakeGithub(pr=pr, refs={
            state["sourceBranch"]: state["sourceSha"],
            state["targetBranch"]: state["targetSha"],
        })
        result = dell_mirror_publish.adopt_or_create(
            github, Path("."), "org/repo", state)
        self.assertTrue(result.get("reconciled"))
        self.assertEqual(github.update_calls, [])

    def test_adopt_or_create_history_updates_on_title_and_body_drift(self):
        state, exported = self._history_state()
        pr = {
            "url": "https://github.com/org/repo/pull/8",
            "number": 8,
            "state": "open",
            "title": "stale title",
            "body": "stale body",
            "headRefName": state["headRef"],
            "baseRefName": state["baseRef"],
            "headRefOid": state["chosenSha"],
            "baseRefOid": state["baseSha"],
        }
        github = _FakeGithub(pr=pr, refs={
            state["headRef"]: state["chosenSha"],
            state["baseRef"]: state["baseSha"],
        })
        with mock.patch.object(
            dell_mr_history_publish,
            "diff_digest",
            return_value=(exported["authoritativeDigest"],
                          exported["authoritativeFiles"]),
        ):
            result = dell_mr_history_publish.adopt_or_create_history(
                github, Path("."), "org/repo", state, exported)
        self.assertTrue(result.get("reconciled"))
        self.assertEqual(len(github.update_calls), 1)
        self.assertEqual(github._pr["title"], dell_mr_history_publish.history_title(state))
        self.assertEqual(github._pr["body"], dell_mr_history_publish.history_body(state, exported))

    def test_adopt_or_create_history_noop_when_metadata_matches(self):
        state, exported = self._history_state()
        pr = {
            "url": "https://github.com/org/repo/pull/8",
            "number": 8,
            "state": "open",
            "title": dell_mr_history_publish.history_title(state),
            "body": dell_mr_history_publish.history_body(state, exported),
            "headRefName": state["headRef"],
            "baseRefName": state["baseRef"],
            "headRefOid": state["chosenSha"],
            "baseRefOid": state["baseSha"],
        }
        github = _FakeGithub(pr=pr, refs={
            state["headRef"]: state["chosenSha"],
            state["baseRef"]: state["baseSha"],
        })
        with mock.patch.object(
            dell_mr_history_publish,
            "diff_digest",
            return_value=(exported["authoritativeDigest"],
                          exported["authoritativeFiles"]),
        ):
            result = dell_mr_history_publish.adopt_or_create_history(
                github, Path("."), "org/repo", state, exported)
        self.assertTrue(result.get("reconciled"))
        self.assertEqual(github.update_calls, [])


class TestLenovoCyrillicRoundtrip(unittest.TestCase):
    def test_lenovo_mr_export_cyrillic_roundtrip_under_cp1251_stdout(self):
        title = "feat(LEL-4421): Исправить кодировку заголовка"
        description = "Многострочное описание\n\n- Проверка кириллицы\n- Без U+FFFD"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bundle = tmp_path / "bundle.git"
            manifest = tmp_path / "manifest.json"
            bundle.write_bytes(b"bundle")
            manifest.write_text("{}", encoding="utf-8")
            request = {
                "token": "tok-1",
                "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/1",
                "mrIid": 1,
                "scope": "open",
            }
            observed = {
                "title": title,
                "description": description,
                "draft": False,
                "sourceBranch": "feat/cyr",
                "targetBranch": "main",
                "sourceSha": "a" * 40,
                "targetSha": "b" * 40,
            }
            exported = {
                "bundle": bundle,
                "manifestPath": manifest,
                "bundleSha256": "1" * 64,
                "manifestDigest": "2" * 64,
            }
            buf = io.BytesIO()
            fake_stdout = io.TextIOWrapper(buf, encoding="cp1251", errors="strict")
            with mock.patch.object(lenovo_mr_export, "validated", return_value=request), \
                 mock.patch.object(lenovo_mr_export, "refresh_request_scope", return_value="open"), \
                 mock.patch.object(lenovo_mr_export, "read_mr", return_value=observed), \
                 mock.patch.object(lenovo_mr_export, "resolve"), \
                 mock.patch.object(lenovo_mr_export, "export", return_value=exported), \
                 mock.patch.object(lenovo_mr_export, "read_discussions", return_value=[]), \
                 mock.patch.object(lenovo_mr_export, "require_same_snapshot"), \
                 mock.patch.object(sys, "stdout", fake_stdout):
                code = lenovo_mr_export.main(
                    ["--request", "req.json", "--request-sha256", "0" * 64],
                    transport=lambda *a, **kw: {},
                )
                fake_stdout.flush()
            self.assertEqual(code, 0)
            decoded = buf.getvalue().decode("utf-8", errors="replace")
            self.assertNotIn("\ufffd", decoded)
            payload = json.loads(decoded)
            self.assertEqual(payload["title"], title)
            self.assertEqual(payload["description"], description)

    def test_lenovo_mr_history_export_cyrillic_roundtrip_under_cp1251_stdout(self):
        title = "feat(LEL-4421): История с кириллицей"
        description = "Описание истории\n\nСтрока 2"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bundle = tmp_path / "bundle.git"
            manifest = tmp_path / "manifest.json"
            bundle.write_bytes(b"bundle")
            manifest.write_text("{}", encoding="utf-8")
            request = {
                "token": "tok-2",
                "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/2",
                "mrIid": 2,
            }
            observed = {
                "title": title,
                "description": description,
                "state": "merged",
                "sourceBranch": "feat/cyr",
                "targetBranch": "main",
                "baseSha": "b" * 40,
                "headSha": "a" * 40,
                "squashSha": None,
                "mergeSha": "c" * 40,
            }
            exported = {
                "representation": "merge",
                "chosenSha": "c" * 40,
                "baseSha": "b" * 40,
                "headRef": "mirror/mr-2-head",
                "baseRef": "mirror/mr-2-base",
                "authoritativeDigest": "d" * 64,
                "authoritativeFiles": ["a.py"],
                "bundle": bundle,
                "manifestPath": manifest,
                "bundleSha256": "1" * 64,
                "manifestDigest": "2" * 64,
            }
            buf = io.BytesIO()
            fake_stdout = io.TextIOWrapper(buf, encoding="cp1251", errors="strict")
            with mock.patch.object(lenovo_mr_history_export, "validated", return_value=request), \
                 mock.patch.object(lenovo_mr_history_export, "read_mr", return_value=observed), \
                 mock.patch.object(lenovo_mr_history_export, "export_history", return_value=exported), \
                 mock.patch.object(lenovo_mr_history_export, "require_same_snapshot"), \
                 mock.patch.object(sys, "stdout", fake_stdout):
                code = lenovo_mr_history_export.main(
                    ["--request", "req.json", "--request-sha256", "0" * 64],
                    transport=lambda *a, **kw: {},
                )
                fake_stdout.flush()
            self.assertEqual(code, 0)
            decoded = buf.getvalue().decode("utf-8", errors="replace")
            self.assertNotIn("\ufffd", decoded)
            payload = json.loads(decoded)
            self.assertEqual(payload["title"], title)
            self.assertEqual(payload["description"], description)


if __name__ == "__main__":
    unittest.main()
