"""Offline op-id request-binding tests for mirror-pr adapter identity."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.mirror_pr import run_mirror_pr

from mirror_pr_fixture import FakeAdapter, RepoFixture


BINDING = {
    "config_sha256": "a" * 64,
    "mapping_sha256": "b" * 64,
    "github_pr": "https://github.example/owner/app/pull/29",
    "gitlab_host": "gitlab.example",
    "gitlab_project": "group/app",
    "gitlab_remote": "https://gitlab.example/group/app.git",
    "repo": "/fixture/repo",
    "base_branch": "master",
    "route_sha256": "c" * 64,
}


class MirrorPrBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = RepoFixture(self.root)
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_pr(self, adapter: FakeAdapter, **kwargs):
        defaults = {"op_id": "mirror-binding-1", "mode": "draft",
                    "squash": False, "state_dir": self.state_dir}
        defaults.update(kwargs)
        return run_mirror_pr(adapter, **defaults)

    def completed_adapter(self) -> FakeAdapter:
        adapter = FakeAdapter(self.fixture)
        adapter.binding = dict(BINDING)
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 0, result)
        self.assertFalse(result["cached"])
        return adapter

    def assert_rebinding_refused(self, field: str, value: str) -> None:
        adapter = self.completed_adapter()
        counts = dict(adapter.counts)
        events = list(adapter.events)
        adapter.binding[field] = value
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 4, result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["cached"])
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-operation-request-conflict")
        self.assertEqual(adapter.counts, counts)
        self.assertEqual(adapter.events, events + ["read_pr"])

    def test_cached_success_with_same_adapter_binding(self):
        adapter = self.completed_adapter()
        counts = dict(adapter.counts)
        result, code = self.run_pr(adapter)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["cached"])
        self.assertTrue(result["resumed"])
        self.assertEqual(adapter.counts, counts)

    def test_fixture_adapter_without_binding_still_caches(self):
        adapter = FakeAdapter(self.fixture)
        self.assertFalse(hasattr(adapter, "binding"))
        first, code = self.run_pr(adapter)
        self.assertEqual(code, 0, first)
        counts = dict(adapter.counts)
        second, code = self.run_pr(adapter)
        self.assertEqual(code, 0, second)
        self.assertTrue(second["cached"])
        self.assertEqual(adapter.counts, counts)

    def test_changed_destination_refused_before_cached_success(self):
        self.assert_rebinding_refused("gitlab_project", "group/other")

    def test_changed_mapping_refused_before_cached_success(self):
        self.assert_rebinding_refused("mapping_sha256", "d" * 64)

    def test_changed_config_refused_before_cached_success(self):
        self.assert_rebinding_refused("config_sha256", "e" * 64)

    def test_changed_route_refused_before_cached_success(self):
        self.assert_rebinding_refused("route_sha256", "f" * 64)


if __name__ == "__main__":
    unittest.main()
