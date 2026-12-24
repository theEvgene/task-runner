"""Offline integration tests for MR diagnostics rebase_failed in overview and set-draft."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

from gitlab_fakes import FakeGitLab, KEY1, SHA1, URL1, add_success_pipeline, run_cli  # noqa: E402

MERGE_ERROR = "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."


class FakeDiagnosticsGitLab(FakeGitLab):
    """Extends the shared overview fixture with MR PUT support for set-draft."""

    def put(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        key, suffix = self._key(path.split("?")[0])
        if key is not None and suffix == "":
            mr = self.mrs[key]
            title = str((body or {}).get("title") or mr["title"])
            is_draft = title.startswith("Draft:")
            mr["title"] = title
            mr["draft"] = is_draft
            mr["detailed_merge_status"] = "draft_status" if is_draft else "mergeable"
            return dict(mr)
        return super().put(host, path, body)


def _new_fixture(*, draft: bool = True, merge_error: str | None = MERGE_ERROR) -> FakeDiagnosticsGitLab:
    fake = FakeDiagnosticsGitLab()
    fake.add_mr(KEY1, SHA1)
    add_success_pipeline(fake, KEY1, SHA1)
    mr = fake.mrs[KEY1]
    mr["draft"] = draft
    mr["title"] = "Draft: feat: mr 11" if draft else "feat: mr 11"
    mr["detailed_merge_status"] = "draft_status" if draft else "mergeable"
    if merge_error is not None:
        mr["merge_error"] = merge_error
    return fake


def _issue_codes(payload: dict[str, Any]) -> list[str]:
    diagnostics = payload.get("diagnostics") or {}
    issues = diagnostics.get("issues") or []
    return [str(item.get("code")) for item in issues if isinstance(item, dict)]


class TestMrDiagnosticsRebaseFailed(unittest.TestCase):
    def test_overview_reports_rebase_failed_for_draft_status_green_ci(self) -> None:
        fake = _new_fixture(draft=True, merge_error=None)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            base_code, base_out = run_cli(["overview", "--url", URL1, *common], fake)
            self.assertEqual(base_code, 0)
            self.assertTrue(base_out.get("ok"))
            self.assertNotIn("rebase_failed", _issue_codes(base_out))

            fake.mrs[KEY1]["merge_error"] = MERGE_ERROR
            code, out = run_cli(["overview", "--url", URL1, *common], fake)
        self.assertEqual(code, 0)
        self.assertTrue(out.get("ok"))
        self.assertIn("rebase_failed", _issue_codes(out))

    def test_set_draft_both_ways_reports_rebase_failed(self) -> None:
        fake = _new_fixture(draft=True, merge_error=MERGE_ERROR)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_ready, o_ready = run_cli(["set-draft", "--url", URL1, "--ready", *common], fake)
            self.assertEqual(c_ready, 0)
            self.assertTrue(o_ready.get("ok"))
            self.assertTrue(o_ready.get("verified"))
            self.assertIn("rebase_failed", _issue_codes(o_ready))

            c_draft, o_draft = run_cli(["set-draft", "--url", URL1, "--draft", *common], fake)
            self.assertEqual(c_draft, 0)
            self.assertTrue(o_draft.get("ok"))
            self.assertTrue(o_draft.get("verified"))
            self.assertIn("rebase_failed", _issue_codes(o_draft))

    def test_optional_read_failures_preserve_ok_verified_and_errors(self) -> None:
        fake = _new_fixture(draft=True, merge_error=MERGE_ERROR)
        del fake.approvals[KEY1]
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_ov, o_ov = run_cli(["overview", "--url", URL1, *common], fake)
            self.assertEqual(c_ov, 0)
            self.assertTrue(o_ov.get("ok"))
            self.assertTrue((o_ov.get("diagnostics") or {}).get("unknown"))
            self.assertIn("rebase_failed", _issue_codes(o_ov))

            c_sd, o_sd = run_cli(["set-draft", "--url", URL1, "--ready", *common], fake)
            self.assertEqual(c_sd, 0)
            self.assertTrue(o_sd.get("ok"))
            self.assertTrue(o_sd.get("verified"))
            self.assertTrue((o_sd.get("diagnostics") or {}).get("unknown"))
            self.assertIn("rebase_failed", _issue_codes(o_sd))


if __name__ == "__main__":
    unittest.main()
