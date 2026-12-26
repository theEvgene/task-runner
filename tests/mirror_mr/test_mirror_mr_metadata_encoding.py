"""Regression tests for Cyrillic Lenovo export roundtrip and PR metadata sync."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
for _p in (TESTS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import dell_mirror_publish  # noqa: E402
import dell_mr_history_publish  # noqa: E402
import github_ops as fake_github  # noqa: E402
import lenovo_mr_export  # noqa: E402
import lenovo_mr_history_export  # noqa: E402


class TestPublishMetadataSync(unittest.TestCase):
    def _open_case(self, drift: bool) -> tuple[dict, dict, dict]:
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
            "body": "stale body" if drift else expected_body,
            "headRefName": state["sourceBranch"],
            "baseRefName": state["targetBranch"],
            "headRefOid": state["sourceSha"],
            "baseRefOid": state["targetSha"],
        }
        refs = {state["sourceBranch"]: state["sourceSha"], state["targetBranch"]: state["targetSha"]}
        return state, pr, refs

    def _history_case(self, drift: bool) -> tuple[dict, dict, dict, dict]:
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
            "body": "stale body" if drift else dell_mr_history_publish.history_body(state, exported),
            "headRefName": state["headRef"],
            "baseRefName": state["baseRef"],
            "headRefOid": state["chosenSha"],
            "baseRefOid": state["baseSha"],
        }
        refs = {state["headRef"]: state["chosenSha"], state["baseRef"]: state["baseSha"]}
        return state, exported, pr, refs

    def test_adopt_or_create_metadata_sync(self):
        for mode in ("open", "history"):
            for drift in (True, False):
                with self.subTest(mode=mode, drift=drift), tempfile.TemporaryDirectory() as tmp:
                    state_path = Path(tmp) / "gh_state.json"
                    if mode == "open":
                        state, pr, refs = self._open_case(drift)
                        exported = None
                    else:
                        state, exported, pr, refs = self._history_case(drift)
                    state_path.write_text(json.dumps({"prs": [pr], "refs": refs}), encoding="utf-8")
                    with mock.patch.dict(os.environ, {"MIRROR_FIXTURE_GH_STATE": str(state_path)}), \
                         mock.patch.object(fake_github, "update_pr", wraps=fake_github.update_pr) as spy_update:
                        if mode == "open":
                            result = dell_mirror_publish.adopt_or_create(fake_github, Path("."), "org/repo", state)
                        else:
                            with mock.patch.object(
                                dell_mr_history_publish,
                                "diff_digest",
                                return_value=(exported["authoritativeDigest"], exported["authoritativeFiles"]),
                            ):
                                result = dell_mr_history_publish.adopt_or_create_history(
                                    fake_github, Path("."), "org/repo", state, exported
                                )
                    self.assertTrue(result.get("reconciled"))
                    self.assertEqual(spy_update.call_count, 1 if drift else 0)
                    updated_pr = json.loads(state_path.read_text(encoding="utf-8"))["prs"][0]
                    if mode == "open":
                        self.assertEqual(updated_pr["title"], state["title"])
                        self.assertIn(f"Source: {state['sourceBranch']}@{state['sourceSha']}", updated_pr["body"])
                        self.assertIn(state["description"], updated_pr["body"])
                    else:
                        self.assertEqual(updated_pr["title"], dell_mr_history_publish.history_title(state))
                        self.assertEqual(updated_pr["body"], dell_mr_history_publish.history_body(state, exported))


class TestLenovoCyrillicRoundtrip(unittest.TestCase):
    def test_lenovo_export_cyrillic_roundtrip_under_cp1251_stdout(self):
        cases = (
            (
                "open",
                lenovo_mr_export,
                "feat(LEL-4421): Исправить кодировку заголовка",
                "Многострочное описание\n\n- Проверка кириллицы\n- Без U+FFFD",
                {"token": "tok-1", "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/1", "mrIid": 1, "scope": "open"},
                {"draft": False, "sourceBranch": "feat/cyr", "targetBranch": "main", "sourceSha": "a" * 40, "targetSha": "b" * 40},
                {"bundleSha256": "1" * 64, "manifestDigest": "2" * 64},
            ),
            (
                "history",
                lenovo_mr_history_export,
                "feat(LEL-4421): История с кириллицей",
                "Описание истории\n\nСтрока 2",
                {"token": "tok-2", "mrUrl": "https://gitlab.example/group/repo/-/merge_requests/2", "mrIid": 2},
                {"state": "merged", "sourceBranch": "feat/cyr", "targetBranch": "main", "baseSha": "b" * 40, "headSha": "a" * 40, "squashSha": None, "mergeSha": "c" * 40},
                {"representation": "merge", "chosenSha": "c" * 40, "baseSha": "b" * 40, "headRef": "mirror/mr-2-head", "baseRef": "mirror/mr-2-base", "authoritativeDigest": "d" * 64, "authoritativeFiles": ["a.py"], "bundleSha256": "1" * 64, "manifestDigest": "2" * 64},
            ),
        )
        for mode, mod, title, description, request, observed_extra, exported_extra in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bundle = tmp_path / "bundle.git"
                manifest = tmp_path / "manifest.json"
                bundle.write_bytes(b"bundle")
                manifest.write_text("{}", encoding="utf-8")
                observed = {"title": title, "description": description, **observed_extra}
                exported = {"bundle": bundle, "manifestPath": manifest, **exported_extra}
                buf = io.BytesIO()
                fake_stdout = io.TextIOWrapper(buf, encoding="cp1251", errors="strict")
                patches = [
                    mock.patch.object(mod, "validated", return_value=request),
                    mock.patch.object(mod, "read_mr", return_value=observed),
                    mock.patch.object(mod, "require_same_snapshot"),
                    mock.patch.object(sys, "stdout", fake_stdout),
                ]
                if mode == "open":
                    patches.extend([
                        mock.patch.object(mod, "refresh_request_scope", return_value="open"),
                        mock.patch.object(mod, "resolve"),
                        mock.patch.object(mod, "export", return_value=exported),
                        mock.patch.object(mod, "read_discussions", return_value=[]),
                    ])
                else:
                    patches.append(mock.patch.object(mod, "export_history", return_value=exported))
                with patches[0], patches[1], patches[2], patches[3]:
                    if mode == "open":
                        with patches[4], patches[5], patches[6], patches[7]:
                            code = mod.main(["--request", "req.json", "--request-sha256", "0" * 64], transport=lambda *a, **kw: {})
                    else:
                        with patches[4]:
                            code = mod.main(["--request", "req.json", "--request-sha256", "0" * 64], transport=lambda *a, **kw: {})
                    fake_stdout.flush()
                self.assertEqual(code, 0)
                decoded = buf.getvalue().decode("utf-8", errors="replace")
                self.assertNotIn("\ufffd", decoded)
                payload = json.loads(decoded)
                self.assertEqual(payload["title"], title)
                self.assertEqual(payload["description"], description)


if __name__ == "__main__":
    unittest.main()
