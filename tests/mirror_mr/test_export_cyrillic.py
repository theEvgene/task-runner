"""Offline parameterized tests for cp1251 Cyrillic roundtrips in Lenovo export main()."""

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.mirror_mr import lenovo_mr_export, lenovo_mr_history_export


CYRILLIC_TITLE = "Исправление кодировки: кириллица в MR"
CYRILLIC_DESC = "Описание на русском языке.\nПроверка переноса строк и символов: №, —, «тест»."


class TestLenovoExportCyrillicMain(unittest.TestCase):
    """Verify both Lenovo export main() entrypoints emit ASCII-safe UTF-8 JSON under cp1251."""

    def test_main_cp1251_cyrillic_roundtrip(self):
        cases = [
            (
                lenovo_mr_export,
                {
                    "title": CYRILLIC_TITLE,
                    "description": CYRILLIC_DESC,
                    "draft": False,
                    "sourceBranch": "feat/cyrillic",
                    "targetBranch": "main",
                    "sourceSha": "a" * 40,
                    "targetSha": "b" * 40,
                },
                {
                    "ancestry": "fast-forward",
                    "sha256": "c" * 64,
                    "bytes": 128,
                    "manifestDigest": "d" * 64,
                    "mergeBase": "e" * 40,
                },
                True,
            ),
            (
                lenovo_mr_history_export,
                {
                    "title": CYRILLIC_TITLE,
                    "description": CYRILLIC_DESC,
                    "sourceBranch": "feat/cyrillic",
                    "targetBranch": "main",
                    "baseSha": "b" * 40,
                    "headSha": "a" * 40,
                    "squashSha": None,
                    "mergeCommitSha": "f" * 40,
                },
                {
                    "ancestry": "merged",
                    "sha256": "c" * 64,
                    "bytes": 128,
                    "manifestDigest": "d" * 64,
                    "mergeBase": "e" * 40,
                    "squashAvailable": False,
                    "authoritativeDigest": "1" * 64,
                    "authoritativeBytes": 64,
                    "authoritativeFiles": 2,
                    "squashDigest": None,
                },
                False,
            ),
        ]

        for mod, observed, exported_extra, has_resolve in cases:
            with self.subTest(module=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bundle_path = tmp_path / "bundle.tar"
                manifest_path = tmp_path / "manifest.json"
                bundle_path.write_bytes(b"")
                manifest_path.write_text("{}", encoding="utf-8")

                req_data = {
                    "token": "tok-1",
                    "mrUrl": "https://gitlab.example/org/repo/-/merge_requests/1",
                    "mrIid": 1,
                    "bundleName": "bundle.tar",
                    "manifestName": "manifest.json",
                }
                req_path = tmp_path / "request.json"
                req_bytes = json.dumps(req_data).encode("utf-8")
                req_path.write_bytes(req_bytes)
                req_sha = hashlib.sha256(req_bytes).hexdigest()

                exported = {"bundle": bundle_path, "manifestPath": manifest_path, **exported_extra}

                out_buf = io.BytesIO()
                err_buf = io.BytesIO()
                fake_stdout = io.TextIOWrapper(out_buf, encoding="cp1251", write_through=True)
                fake_stderr = io.TextIOWrapper(err_buf, encoding="cp1251", write_through=True)

                patches = [
                    patch.object(sys, "stdout", fake_stdout),
                    patch.object(sys, "stderr", fake_stderr),
                    patch.object(mod, "validated", return_value=req_data),
                    patch.object(mod, "read_mr", return_value=observed),
                    patch.object(mod, "export", return_value=exported),
                ]
                if has_resolve:
                    patches.append(patch.object(mod, "resolve", return_value=None))

                with patches[0], patches[1], patches[2], patches[3], patches[4]:
                    if has_resolve:
                        with patches[5]:
                            rc = mod.main(
                                ["--request", str(req_path), "--request-sha256", req_sha],
                                transport=object(),
                            )
                    else:
                        rc = mod.main(
                            ["--request", str(req_path), "--request-sha256", req_sha],
                            transport=object(),
                        )

                self.assertEqual(rc, 0)
                raw = out_buf.getvalue().decode("utf-8")
                self.assertNotIn("\ufffd", raw)
                payload = json.loads(raw)
                self.assertEqual(payload["title"], CYRILLIC_TITLE)
                self.assertEqual(payload["description"], CYRILLIC_DESC)
                self.assertEqual(payload["mergeBase"], exported["mergeBase"])


if __name__ == "__main__":
    unittest.main()
