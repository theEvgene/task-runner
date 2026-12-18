"""Offline Ready-transition race regression tests for mirror-pr."""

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

DRIFTED = "1" * 40
OTHER_BASE = "2" * 40


class RaceAdapter(FakeAdapter):
    """Existing fixture adapter with hooks around the Ready/Draft write."""

    def __init__(self, fixture: RepoFixture) -> None:
        super().__init__(fixture)
        self.after_mirror_check = None
        self.before_draft_write = None
        self.after_draft_write = None

    def observe_mirror(self, pr: dict, mr: dict, *, plan: dict) -> dict:
        result = super().observe_mirror(pr, mr, plan=plan)
        callback = self.after_mirror_check
        self.after_mirror_check = None
        if callback is not None:
            callback(self, mr)
        return result

    def set_gitlab_mr_draft(self, url: str, *, draft: bool) -> None:
        before = self.before_draft_write
        self.before_draft_write = None
        if before is not None:
            before(self, url, draft)
        super().set_gitlab_mr_draft(url, draft=draft)
        after = self.after_draft_write
        self.after_draft_write = None
        if after is not None:
            after(self, url, draft)


class MirrorPrReadyRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self, name: str) -> tuple[RepoFixture, RaceAdapter, Path]:
        case_root = self.root / name
        case_root.mkdir()
        fixture = RepoFixture(case_root)
        adapter = RaceAdapter(fixture)
        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        adapter.github_ci = {"state": "none"}
        return fixture, adapter, case_root / "state"

    def run_pr(self, adapter: RaceAdapter, state_dir: Path):
        return run_mirror_pr(
            adapter, op_id="mirror-ready-race", mode="ready-if-clean",
            squash=False, state_dir=state_dir)

    def test_feature_head_drift_after_gate_refuses_before_ready_write(self):
        for side in ("github", "gitlab"):
            with self.subTest(side=side):
                _, adapter, state_dir = self.case("head-" + side)

                def drift(active: RaceAdapter, _mr: dict, side: str = side) -> None:
                    setattr(active, side + "_branch", DRIFTED)

                adapter.after_mirror_check = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 4, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"],
                                 "mirror-pr-sha-drift")
                self.assertEqual(adapter.counts["set_draft"], 0)
                self.assertTrue(adapter.mr["draft"])
                self.assertNotIn("ready", result["steps"])

    def test_base_drift_after_gate_refuses_before_ready_write(self):
        for side in ("github", "gitlab"):
            with self.subTest(side=side):
                _, adapter, state_dir = self.case("base-" + side)

                def drift(active: RaceAdapter, _mr: dict, side: str = side) -> None:
                    setattr(active, side + "_master", OTHER_BASE)

                adapter.after_mirror_check = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 4, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"],
                                 "mirror-pr-stale-base")
                self.assertEqual(adapter.counts["set_draft"], 0)
                self.assertTrue(adapter.mr["draft"])
                self.assertNotIn("ready", result["steps"])

    def test_actual_mr_drift_after_gate_refuses_before_ready_write(self):
        mutations = (
            ("url", "https://gitlab.example/group/app/-/merge_requests/99",
             "mirror-pr-mr-identity-mismatch"),
            ("head_sha", DRIFTED, "mirror-pr-sha-drift"),
            ("target_branch", "other", "mirror-pr-mr-identity-mismatch"),
            ("source_branch", "other", "mirror-pr-mr-identity-mismatch"),
            ("base_sha", OTHER_BASE, "mirror-pr-mr-identity-mismatch"),
            ("draft", False, "mirror-pr-mr-identity-mismatch"),
        )
        for field, value, expected_code in mutations:
            with self.subTest(field=field):
                _, adapter, state_dir = self.case("mr-" + field)

                def drift(active: RaceAdapter, _mr: dict, field: str = field,
                          value=value) -> None:
                    active.mr[field] = value

                adapter.after_mirror_check = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 4, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"], expected_code)
                self.assertEqual(adapter.counts["set_draft"], 0)
                self.assertNotIn("ready", result["steps"])

    def test_head_change_between_check_and_write_fails_closed(self):
        _, adapter, state_dir = self.case("head-between")

        def change_head(active: RaceAdapter, _url: str, _draft: bool) -> None:
            active.mr["head_sha"] = DRIFTED

        adapter.before_draft_write = change_head
        result, code = self.run_pr(adapter, state_dir)
        self.assertEqual(code, 3, result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-write-unverified")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertFalse(adapter.mr["draft"])
        self.assertEqual(result["steps"]["ready"]["attempted"], True)
        self.assertEqual(result["steps"]["ready"]["verified"], False)

    def test_feature_head_change_during_write_fails_closed(self):
        for side in ("github", "gitlab"):
            with self.subTest(side=side):
                _, adapter, state_dir = self.case("during-" + side)

                def drift(active: RaceAdapter, _url: str, _draft: bool,
                          side: str = side) -> None:
                    setattr(active, side + "_branch", DRIFTED)

                adapter.before_draft_write = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 3, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"],
                                 "mirror-pr-write-unverified")
                self.assertEqual(adapter.counts["set_draft"], 1)
                self.assertEqual(result["steps"]["ready"]["verified"], False)

    def test_base_change_during_write_fails_closed(self):
        for side in ("github", "gitlab"):
            with self.subTest(side=side):
                _, adapter, state_dir = self.case("base-during-" + side)

                def drift(active: RaceAdapter, _url: str, _draft: bool,
                          side: str = side) -> None:
                    setattr(active, side + "_master", OTHER_BASE)

                adapter.before_draft_write = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 3, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"],
                                 "mirror-pr-write-unverified")
                self.assertEqual(adapter.counts["set_draft"], 1)
                self.assertEqual(result["steps"]["ready"]["verified"], False)

    def test_post_write_readback_rejects_mr_url_sha_base_and_draft_drift(self):
        mutations = (
            ("url",
             "https://gitlab.example/group/app/-/merge_requests/99"),
            ("head_sha", DRIFTED),
            ("target_branch", "other"),
            ("source_branch", "other"),
            ("base_sha", OTHER_BASE),
            ("draft", True),
            ("draft", None),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                _, adapter, state_dir = self.case("after-" + field + ("-null" if value is None else ""))

                def drift(active: RaceAdapter, _url: str, _draft: bool,
                          field: str = field, value=value) -> None:
                    active.mr[field] = value

                adapter.after_draft_write = drift
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 3, result)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"],
                                 "mirror-pr-write-unverified")
                self.assertEqual(result["outcome"], "unknown")
                self.assertEqual(adapter.counts["set_draft"], 1)
                self.assertEqual(result["steps"]["ready"]["attempted"], True)
                self.assertEqual(result["steps"]["ready"]["verified"], False)

    def test_resume_after_changed_head_ready_attempt_stays_failed_closed(self):
        _, adapter, state_dir = self.case("resume-drift")

        def change_head(active: RaceAdapter, _url: str, _draft: bool) -> None:
            active.mr["head_sha"] = DRIFTED

        adapter.before_draft_write = change_head
        first, code = self.run_pr(adapter, state_dir)
        self.assertEqual(code, 3, first)
        self.assertEqual(first["outcome"], "unknown")

        second, code = self.run_pr(adapter, state_dir)
        self.assertEqual(code, 3, second)
        self.assertFalse(second["ok"])
        self.assertEqual(second["outcome"], "unknown")
        self.assertEqual(second["error"]["code"], "mirror-pr-write-unknown")
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertFalse(second.get("ready_applied", False))


if __name__ == "__main__":
    unittest.main()
