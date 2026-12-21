"""Offline integration tests for auto-merge writes with unreachable approval_state.

Corporate DevPlatform approvals are authoritative for gitlab.tcsbank.ru, where
the legacy GitLab /approval_state endpoint may return 404. Auto-merge must make
zero requests to /approval_state during inspection and write preflights, while
still stopping writes once the external approval is withdrawn.
"""

from __future__ import annotations

import json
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
    from test_auto_provider import FakeProviderGitLab, HOST, PROJECT, SHA1, URL, thread
except ImportError:  # pragma: no cover - package execution path
    from tests.t_gitlab.test_auto_provider import FakeProviderGitLab, HOST, PROJECT, SHA1, URL, thread

from t_gitlab import auto_engine  # noqa: E402
from t_gitlab.auto_provider import Provider  # noqa: E402
from t_gitlab.auto_store import Store  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

NOW = 1_800_000_000.0


class ApprovalStateUnreachableGitLab(FakeProviderGitLab):
    """Corporate fake whose /approval_state endpoint always returns 404."""

    def __init__(self) -> None:
        super().__init__()
        self.approval_state_requests: list[str] = []

    def _record_approval_state(self, path: str) -> None:
        self.approval_state_requests.append(path.split("?", 1)[0])
        raise TGitlabError("gitlab_not_found", "404 Not Found", exit_code=1)

    def get(self, host: str, path: str):
        bare = path.split("?", 1)[0]
        if bare.endswith("/approval_state"):
            self._record_approval_state(path)
        return super().get(host, path)

    def paginate(self, host: str, path: str):
        bare = path.split("?", 1)[0]
        if bare.endswith("/approval_state"):
            self._record_approval_state(path)
        return super().paginate(host, path)


class AutoApprovalWritesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = ApprovalStateUnreachableGitLab()
        self.fake.add_mr(11)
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

    def test_resolve_and_merge_with_unreachable_approval_state_never_requests_endpoint(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])
        self.assertEqual(len(self.fake.merge_calls), 1)
        self.assertEqual(self.fake.mr["state"], "merged")
        self.assertEqual(self.fake.approval_state_requests, [])
        row = self.row()
        self.assertEqual(row["status"], "merged")
        self.assertIsNone(row["pending"])
        self.assertEqual(json.loads(row["threads"]), {})

    def test_withdrawn_approval_after_resolve_stops_remaining_resolves_and_merge(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False), "d2": thread("d2", resolved=False)}
        withdrawn = {"done": False}

        def withdraw_approval(disc_id: str, disc: dict) -> None:
            if not withdrawn["done"]:
                self.fake.approvals = {"approved_by": [{"user": {"id": "55555555-5555-4555-8555-555555555555", "username": "bot"}}]}
                withdrawn["done"] = True

        self.fake.on_put_resolve = withdraw_approval
        summary = self.tick()
        self.assertTrue(summary["ok"])
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])
        self.assertFalse(self.fake.discussions["d2"]["notes"][0]["resolved"])
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.fake.approval_state_requests, [])
        row = self.row()
        self.assertEqual(row["status"], "active")
        self.assertIsNone(row["pending"])
        writes = list(self.fake.put_calls)
        self.tick()
        self.assertEqual(self.fake.put_calls, writes)
        self.assertEqual(self.fake.merge_calls, [])
        self.assertEqual(self.fake.approval_state_requests, [])
        self.assertEqual(self.row()["status"], "active")


if __name__ == "__main__":
    unittest.main()
