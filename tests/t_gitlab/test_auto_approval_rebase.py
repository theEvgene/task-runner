"""Offline regression for DevPlatform-approved MR !700 with GitLab approval_state 404.

Corporate DevPlatform approvals are authoritative on gitlab.tcsbank.ru, where
the legacy GitLab /approval_state endpoint may return 404. A need_rebase MR with
external DevPlatform approval must trigger exactly one rebase, must never merge
with the stale pre-rebase SHA, and must make zero /approval_state requests.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

try:
    from test_auto_provider import ENC, FakeProviderGitLab, HOST, PROJECT, SHA1, SHA2, TARGET_TIP
except ImportError:  # pragma: no cover - package execution path
    from tests.t_gitlab.test_auto_provider import ENC, FakeProviderGitLab, HOST, PROJECT, SHA1, SHA2, TARGET_TIP

from t_gitlab import auto_engine  # noqa: E402
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

NOW = 1_800_000_000.0
IID = 700
URL = f"https://{HOST}/{PROJECT}/-/merge_requests/{IID}"
MR_PATH = f"/projects/{ENC}/merge_requests/{IID}"


class ApprovalState404RebaseGitLab(FakeProviderGitLab):
    """Corporate fake: MR !700 needs rebase, /approval_state always returns 404."""

    def __init__(self) -> None:
        super().__init__()
        self.mr["iid"] = IID
        self.mr["web_url"] = URL
        self.mr["detailed_merge_status"] = "need_rebase"
        self.approvals = {
            "approved_by": [{"user": {"id": "44444444-4444-4444-8444-444444444444", "username": "reviewer"}}],
            "source": "devplatform",
            "sha": SHA1,
        }
        self.add_mr(IID)
        # No ancestry yet: the target tip is not reachable from the current head,
        # so the one rebase must be a real PUT /rebase, not an up-to-date no-op.
        self.ancestors.discard((TARGET_TIP, SHA1))
        self.approval_state_requests: list[str] = []

    def _mr_key(self, bare: str):
        if bare == MR_PATH:
            return ""
        if bare.startswith(MR_PATH + "/"):
            return bare[len(MR_PATH):]
        return None

    def _fail_approval_state(self, path: str) -> None:
        self.approval_state_requests.append(path.split("?", 1)[0])
        raise TGitlabError("gitlab_not_found", "404 Not Found", exit_code=1)

    def get(self, host: str, path: str):
        bare = path.split("?", 1)[0]
        if bare.endswith("/approval_state"):
            self._fail_approval_state(path)
        return super().get(host, path)

    def paginate(self, host: str, path: str):
        bare = path.split("?", 1)[0]
        if bare.endswith("/approval_state"):
            self._fail_approval_state(path)
        return super().paginate(host, path)

    def put(self, host: str, path: str, body: dict | None = None):
        result = super().put(host, path, body)
        if self._mr_key(path.split("?", 1)[0]) == "/rebase":
            # GitLab rebased the branch to SHA2; model the refreshed mergeability
            # and the new pipeline for the rewritten head.
            self.mr["detailed_merge_status"] = "mergeable"
            self.pipelines = [{"id": 7, "sha": self.next_rebase_sha, "status": "success"}]
            self.details[7]["sha"] = self.next_rebase_sha
        return result


class AutoApprovalRebaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ApprovalState404RebaseGitLab()
        self.provider = Provider(self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "auto.sqlite3")
        self.store.configure(host=HOST, project=PROJECT, target_branch="main", observe_only=False,
                             resolve_discussions=True, enabled=True, user_id=42)
        p = patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform)
        p.start()
        self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"T_GITLAB_AUTO_LOCK_DIR": str(Path(self.tmp.name) / "locks")})
        env.start()
        self.addCleanup(env.stop)

    def tick(self) -> dict:
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform):
            return auto_engine.tick(self.store, self.provider, NOW)

    def row(self) -> dict:
        return self.store.get(URL)

    def test_devplatform_approved_need_rebase_rebases_once_without_stale_sha_merge_or_approval_state(self) -> None:
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.approval_state_requests, [])
        self.assertEqual(self.fake.rebase_calls, [{}])
        self.assertEqual(self.fake.merge_calls, [])
        row = self.row()
        self.assertEqual(row["status"], "active")
        self.assertIsNone(row["pending"])
        self.assertEqual(row["sha"], SHA2)
        self.assertEqual(self.fake.mr["sha"], SHA2)

        # The rewritten head can be merged on a later tick, but never with SHA1.
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.approval_state_requests, [])
        self.assertEqual(self.fake.rebase_calls, [{}])
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.merge_calls[0]["sha"], SHA2)
        self.assertFalse(any(call.get("sha") == SHA1 for call in self.fake.merge_calls))
        self.assertEqual(self.fake.mr["state"], "merged")
        self.assertEqual(self.row()["status"], "merged")


if __name__ == "__main__":
    unittest.main()
